# Data: what's needed, what's stored, what it's for

The bot has no Yahoo access: it knows the league only through Nico's taps and
screenshots. Everything else it fetches itself. This page lists both, where
each piece is stored, and what uses it. Keep it current when a source or a
stored field changes.

## 1. What Nico sends

| When | What | Feeds |
|---|---|---|
| Every recommendation | Done / Other drop / Taken / Skip | My roster, the add budget (36 a season, 2 a week), the add scorecard |
| Any time, any week | A matchup page header on Yahoo's **website** (the one with "Orig Proj" and "Live Proj") | Yahoo's forecast from before the week ("Orig Proj": Yahoo keeps it, so no need to beat the first game), for both teams; mine also in `results[w].yahoo_orig`. Each of the 8 matchups has its page |
| **Monday, before the first game** | League > **All Matchups** in the app, scrolled through all 8 matchups (the new week at 0.00) | Yahoo's forecast for all 16 teams in one go (the app has no "Orig Proj"), the week's pairings (season odds) |
| Monday (optional) | The same, with the week picker on last week | Yahoo's final for every team: the results both forecasts are checked against |
| Monday | League > **Standings** (the app, or the website's Standings table) | Playoff and title odds |
| Monday, and when the plan asks | League > **Transactions**, back to the date the plan names | The other 15 rosters, free agents, how much each team streams |
| Monday before games, then any time | My **Matchup** tab, scrolled through both rosters | Both rosters and slots, Yahoo's injury tags on both (DTD, O, IR...: `state.injury_tags`, as DFO's status would count, until his team plays), the live score (the banked points the plan uses, until the next screenshot; box scores add only the nights since), Yahoo's first forecast of my matchup, Yahoo's per-player projections |
| Playoffs (weeks 24-26) | `/opp Team Name` | Who I'm playing |
| When Yahoo tags a player of mine DTD or O and a screenshot didn't carry it | `/dtd Name`, `/out Name` (`/healthy Name` undoes) | His play odds as DFO's status would set them (`state.injury_tags`, laid over DFO's chart by `bot/common.team_lines`) until his team has played or DFO lists him; DFO's news wins |

### Sending as many screenshots as you like
Duplicates and extras are safe; each kind is checked before it changes anything:
- **Transactions**: every move is keyed, so overlapping screenshots apply nothing twice; an add learned twice counts once.
- **Matchup**: rows are read once per player. The week picker's label decides the week; scrolled screenshots
  without it take the label of the one sent with them. Another week's matchup changes no roster or score:
  a past week's score is kept as Yahoo's final (`results[w].yahoo_final`), and the rows are archived.
  Yahoo's final decides the week's result (Monday's report, `results[w].final`, the scoreboard's margin);
  box scores only when there's none, as they guess the opponent's lineup.
  Before any games, the top card's numbers are read as Yahoo's projection with the score 0 - 0
  ("Games Played 0/43" for both).
  The opponent's side doesn't show IR slots: players it leaves out are kept (up to 2, less the ones new
  players replaced, none of those on waivers; all of them when a shown player came from another team,
  which reads as a trade and asks for the team page), `ingest.save_opponent` (2026-11-01).
- **All Matchups**: each team's latest score replaces the previous one, and the first one seen is kept
  (`first`). Unlabeled scrolled screenshots take the week of the labeled one before them.
- **Website matchup headers**: the week is the label if in view, else the latest week those two teams meet;
  sending one again just rewrites the same numbers.
- **Standings**: older standings (fewer weeks played) never replace newer ones; the same week's add up.
- **Team pages**: without `/opp`, a page goes to the roster sharing at least half its players, else mine
  (a full reset of my own roster counts no adds when most players are new).
- Not handled: a single day's Matchup view. Its per-player numbers are that day's; the archive marks rows
  from the Matchup Totals view (`view` = totals), and only those are Yahoo's week projections.

## 2. What the bot fetches itself
- **NHL API**: schedule, rosters, box scores (also the goalies dressed each game, for start shares) and game logs (the results, re-fetchable any time), standings, past seasons' stats. Game rows come from the stats API (api.nhle.com/stats/rest); its queries must be written as nhl.com's are (since 2026-12-18; `clients/nhl_stats.py`), and when it fails the missing games are rebuilt from the game center's box score, play-by-play and shift charts (`clients/nhl_gamecenter.py`, cached per game). Settled 20-day windows are also kept in the private data repo (`nhl_stats/`), restored if the cache is lost.
- **DailyFaceoff**: line charts and injuries (with each injured player's latest news, whose timeline
  "rest of the season", "four more weeks" sets his return: `clients/injury_news.py`), confirmed
  starting goalies (read fresh every run 19-22 Helsinki, `bot/goalie_news.py`; GamedayTweets is
  behind a Cloudflare bot check), preseason projections. ESPN's injury feed has a structured return date too
  (`scripts/injury_sources.py`), not used yet.

Kept in `data/cache/gm` between runs (GitHub's cache, not committed; current data expires in hours).

## 3. What is stored, and what uses it

**Public repo, `state/`, committed by every run** (our own numbers, plus Yahoo team totals and position eligibility, approved):

| File / field | Holds | Used for |
|---|---|---|
| `roster.json`, `league.json`, `positions.json` | All 16 rosters, waivers, how current league moves are, Yahoo eligibility | Every lineup, add and trade decision |
| `ledger.json` `adds`, `decisions` | Every add made, every tap | The add budget; how suggested adds turned out (`scripts/scorecard.py`) |
| `ledger.json` `trade_market` | Each Tuesday's trade market: the trades suggested, sell-high and buy-low lists, playoff games | The dashboard's Season tab; later, which suggestions were made and how they turned out |
| `results[week]` | Our plan's forecast of my matchup (first and latest), the final, live checks (Yahoo's score and projection vs box scores), `yahoo_first`, `yahoo_final` | Checking P(win) and its spread (`scripts/check_sigma.py`) |
| `league_weeks[week]` | Pairings; each team's Yahoo score and projection (latest, and `first`), and from the website `orig_proj` / `live_proj`; `ours`: our forecast of all 16 teams at the week's first plan | Season odds; scoring our forecasts against Yahoo's, 16 team-weeks a week (roadmap item 7) |
| `standings` | W-L-T and points for | Playoff and title odds (`engine/season.py`) |
| `add_pools` | Every add candidate each plan weighed | Solving the add price that paces 36 adds (`engine/addprice.py`) |
| `league_adds` | Other teams' pickups | Opponent streaming profiles (roadmap item 5) |
| `day_rosters` | Mine and my opponent's roster before each day's first puck | Scoring each day with that day's players |
| `my_days`, `my_players`, `draft_roster` | My active roster's ids each day all season (backfilled from git history to Sep 29), who they are, and the roster I drafted | The scoreboard: each week, my points vs the drafted roster's (`engine/scorecard.week_value`, in `results[w].value`) |
| `move_forecasts`, `moves_checked` | The plan's last values of each move it held (logged by every plan run; Landeskog's and Meriläinen's from git history), and each move I made checked over its first 3 weeks | Each move against the team before it, and against its forecast (`bot/weekly.check_moves`, Monday's result) |
| `league_weeks[w].points_for` | Each team's points for after week w (cumulative), from Standings screenshots (weeks 1-3 backfilled) | Every team's week against our forecast (`scripts/check_forecasts.py`) |
| `xfp_log.csv` | Each Monday, every NHL player: points per game, ice time, durability; goalies' start share, save %, points per start; everyone's expected points in the week (`week_games`, `week_xfp`) | Projection accuracy player by player against box scores (roadmap item 2); where we differ from Yahoo |

**Private repo `nybnic/FantasyNHLAssistantGM-data`** (third-party data; the workflow checks it out into `archive/` and pushes):

| Folder | Holds | Used for |
|---|---|---|
| `dfo_lines/YYYY/DATE.csv` | DFO line charts, all 32 teams, once a game day; from 2026-10-13 with injured players' latest news | Whether line and PP roles predict points; stash candidates (roadmap item 8) |
| `yahoo_matchup/YYYY/TIME.csv` | Every player row of my matchup screenshots: view, slot, points so far, Yahoo's projection, both teams | Yahoo's player projections against ours and the results |
| `screenshots/YYYY/TIME_MESSAGE_KIND.jpg` + `.json` | Every screenshot Nico sends, as Telegram delivered it (kind `unread` if nothing could be read), and what the bot read from it | Checking misreads, and turning real screenshots into tests (Nico, 2026-10-05) |

Screenshots are kept from 2026-10-05 on. Telegram shrinks a photo to 1280 px on its long side, so a
zoomed-out page reads badly: zoom in, or send it as a file (kept as sent).

## 4. Checking forecasts after the fact
From week 2 on, each week has, before any games: our forecast of all 16 teams and of every player, and
Yahoo's forecast of all 16 teams (All Matchups) and of my matchup's players. The results come from box
scores, and from Yahoo's finals where screenshots give them. Ours for every team is checked by
`scripts/check_forecasts.py` (each week's points for from Standings screenshots: send them every Monday);
Yahoo's needs the All Matchups screenshots (roadmap item 7). Week 1: Yahoo's original projection of my matchup only
(188.20 - 165.01, from the website); ours for all 16 teams is rebuilt after the fact
(`scripts/retro_forecast.py`: drafted rosters as of Sep 29, no injury report or confirmed goalies),
marked `retro`.
