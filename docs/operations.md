# Operations

## How it runs
- **GitHub Actions** (`.github/workflows/assistant_gm.yml`): started every 30 min,
  09:00-21:30 UTC, and 30 and 15 min before midnight Pacific (the daily plan, before
  Yahoo's day turns: 06:30/06:45 UTC in US summer time, 07:30/07:45 in winter), by the relay's Cloudflare crons (`relay/wrangler.toml`), and
  by the relay on each Telegram message. The workflow's own cron is only a
  backup: GitHub ran it ~3 times a day. Changing the crons needs `npx wrangler
  deploy` in `relay/`; `tests/test_relay.py` checks they cover the briefing window. The concurrency group `assistant-gm` runs one at a time; a newer
  queued run replaces an older queued one (shown as "cancelled", harmless).
- Each run: checkout **latest `main`** -> `python main.py` -> commit `state/` ->
  `git pull --rebase` -> push. A whole run is ~20-40 s; the weekly plan adds
  ~1 min (DFO lines for 32 teams + move search).
- **Relay** (`relay/`, a Cloudflare Worker + D1): Telegram's webhook target.
  Queues updates until a run acks them by offset, and dispatches the workflow
  (on each message and on its crons).
  Setup is in the README.
- **Cache**: `data/cache/gm` is kept between runs by `actions/cache` (past
  seasons never expire; current data expires in hours). When a refetch fails,
  a copy up to 2 days old is used instead (`clients/cache.STALE_LIMIT`), with a
  warning in the log.
- **NHL game rows, in order**: (1) the stats API, its queries written as it accepts them
  (the rules: the top of `clients/nhl_stats.py`); (2) refused or incomplete: the fullest cached copy plus
  box scores for the games since (`clients/nhl_gamecenter.py`); (3) cache lost: settled
  20-day windows come back from `nhl_stats/` in the private data repo (written once each by
  the bot, ~5 MB for four seasons), as refetching them takes 10+ min, over the 12-min limit.
  The data check gives the API's own reason ("400 Unsupported request (SORT)"); then run
  Check `probe-box`, and fix `games_filter`, `season_filter` or `_sort`.
- **Failures**: each step (Telegram updates, NHL teams, /trade, weekly plan,
  briefing) runs even if an earlier one failed; the run then goes red and
  Telegram gets one alert a day naming the step. A weekly plan counts as sent
  only once its message is out, so a failed one is retried by the next run.
- **Data check**: a data source that fails or is served from an old cached copy
  (DailyFaceoff lines, starting goalies, projections; NHL schedule, rosters, stats)
  gets one Telegram line a day, with what it means for the advice
  (`clients/health.py`, `bot/daily.alert_health`). The run itself stays green.
| 2026-12-18 | From ~12:00 UTC the NHL stats REST API (api.nhle.com/stats/rest) answers every game query with 400 "Unsupported request" (SEASON, GAME_DATE, PARAM...), from GitHub and from here. Each run fell back to its last copy, through 2026-12-17, so box scores after that were missing (projections a day stale, the nights since the last matchup screenshot unbanked) | `clients/nhl_gamecenter.py`: the missing games' rows rebuilt in the stats API's shape from the game center (api-web: box score, play-by-play) and the shift charts (PP ice time), appended to the fullest copy, each game cached for good after 2 days; checked on Dec 18's games, 73 skaters, 0 mismatches against the NHL's own game logs. Health says "stats API down: games through ... from the last copy, the rest from box scores". Whole past seasons rebuilt this way take ~4 min each (2026-12-20) |
| 2026-12-20 | DailyFaceoff's team pages dropped `sortedTeams` (now `nhlTeams`, slugs and names only): the team list fetch failed (`KeyError`), hidden by the 30-day cache | `dfo_lines._team_list` reads either, the NHL codes from a slug table (`SLUG_TO_NHL`) |

## Checking a change against live data
`.github/workflows/check.yml` ("Check", run by hand: Actions > Check > Run
workflow, or the API) runs a dry run, `explain_week`, `/trade` suggestions or
a backtest on GitHub's runners, with the bot's NHL data cache (read only).
It sends nothing, commits nothing and gets no secrets; the output is the job
log (public, like the repo). For a development sandbox without network access
to the NHL and DailyFaceoff APIs. `explain-week` lists the top 60 moves and
takes an optional `players` input (comma-separated free agents to score too,
like `--add`; then every move is listed), e.g. to weigh a drop Nico is considering,
and an `ir` input (players of mine to treat as on IR+, `--ir`, this run only) for a
move made in Yahoo that the bot hasn't been told about yet.
`schedule` prints every NHL game day by day for this week and next
(`scripts/schedule.py`). `scoreboard` prints the season's scoreboard (each week:
your points vs the drafted roster's, `scripts/scorecard.py`). `probe-box` lists the
cached NHL stats rows by game date, what one request to the stats API answers now,
and my players' games this week (`scripts/probe_box.py`): the first check when the
banked score disagrees with Yahoo's.

## Secrets
| Where | Name | Used for |
|---|---|---|
| GitHub | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Sending, reading |
| GitHub | `RELAY_URL`, `RELAY_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` | Relay (optional) |
| GitHub | `ARCHIVE_DEPLOY_KEY` (SSH private key; its public half is a write deploy key on the private `nybnic/FantasyNHLAssistantGM-data`) | The data archive: DFO line charts, Yahoo matchup rows (optional: without it the steps skip). The key needs **write access**; each run checks with a dry-run push and the data check reports a no |
| Cloudflare | `GITHUB_TOKEN` (fine-grained, Actions r/w), `RELAY_TOKEN`, `WEBHOOK_SECRET` | Relay |

GitHub masks secrets in logs, but anything the bot *sends to Telegram* isn't
masked: `notify/telegram.TelegramError` and the failure alert strip the token.

## Dashboard (GitHub Pages)
`site/index.html` is ours; `site/data.json` is written by every plan run
(`bot/weekly.dashboard_data`: the Board plus the plan in the message's words, the
schedule grid and the add budget) and committed with the state. `index.html?card`
is the compact card the plan message's image is a screenshot of (`notify/snapshot.py`,
headless Chromium installed by the workflow, cached; without it the old matplotlib
schedule chart goes out). The workflow's `deploy-dashboard` job publishes
`site/` when `data.json` changed, and `dashboard.yml` publishes it when a push
changes `index.html` (one Pages deploy at a time). Each Telegram Dashboard button
links the page with a unique `?v=` so the in-app browser loads it fresh, and data
from another version of the page shows "updating" instead of breaking it
(2026-10-09: a page change waited hours for a plan run, then a fresh page met
cached data and showed "No plan yet"). The message goes out during the run and the
publish waits in GitHub's queue after it (2-15 min), so on nybnic.github.io the page
also reads main's `data.json` through GitHub's API (committed at the run's end; 60
reads an hour per address, unauthenticated) and shows whichever is newer. One-time setup: repo Settings > Pages >
Source: GitHub Actions. The page is public (like `state/`) and marked
noindex. Preview a dry run's copy: `python -m http.server 8765 --directory data/charts`.

## State files (bot-owned, committed every run)
| File | Holds | Changed by |
|---|---|---|
| `state/roster.json` | My players and Yahoo slots | Done taps (lineups, adds), `/myteam` pastes and screenshots, matchup screenshots, `scripts/seed_roster.py` |
| `state/positions.json` | Yahoo position eligibility per player (free agents use it) | Every Yahoo screenshot or paste; seeded once by `scripts/seed_positions.py` |
| `state/league.json` | The other 15 rosters + a `taken` list, waivers, and `moves_through` (the time every league move is known through) | Transactions screenshots, `/opp` pastes, matchup screenshots, `/taken`, `scripts/seed_league.py` |
| `archive/dfo_lines/YYYY/DATE.csv` in the **private** `nybnic/FantasyNHLAssistantGM-data` | DFO's line charts, all 32 teams, once a game day (13:00 ET, or 30 min before an earlier first puck): line, PP/PK unit, slot, injury, game-time decision, NHL id. Third-party data, so never in this repo | The workflow checks it out into `archive/` (gitignored) and pushes; `bot/dfo_archive.py` writes |
| `archive/yahoo_matchup/YYYY/TIME.csv` in the same private repo | Every player row of my matchup screenshots: slot, points so far and Yahoo's week projection, both teams. Third-party data, so never in this repo (Nico, 2026-10-03) | `bot/ingest.archive_matchup`, when a matchup screenshot is read |
| `state/xfp_log.csv` | Every NHL roster player's projection (xFP, TOI, PP TOI, games, durability; goalies: start share, save %, points per start) and owner, plus his expected points in the week's remaining games (`week_games`, `week_xfp`), at each fantasy week's first run: what the model believed, for in-season checks | The week's first run (`bot/xfp_log.py`), appended |
| `state/ledger.json` | The season's record (`gm_state.LEDGER_KEYS`): the adds ledger (`adds`: what the add budget counts), every tap (`decisions`), league moves applied (`transactions_seen`, `league_adds`), each day's rosters before its first puck (`day_rosters`: banked points), standings, the latest matchup score, each week's plans and result (`results`), every team's weekly forecasts (`league_weeks`), each week's add candidates (`add_pools`, which the add price is solved over), playoff opponents | Every run (via `state/gm_state.py`) |
| `state/gm_state.json` | The run's bookkeeping: Telegram offset, pending cards, sent briefings/plans, the plan Nico has seen (`plan`: its moves, their cards), screenshot buffers, flags. Loaded together with the ledger as one dict | Every run |
| `state/board.json` | The latest plan's Board (`bot/board.py`): the matchup, the add budget and price, every add/drop weighed with its status (plan, passes, fails), when and why, the plan's moves and why it changed. Plus the breakdowns the dashboard draws: each team's rest of week by player and stat (`teams`) and each shown player's per-game numbers (`players`, one a line). What `explain_week` prints; git history keeps every one | Each weekly plan and evening news check |

## The add budget (`state["adds"]`)
Every add counts once, however the bot learns of it: a Done tap (dated the
day of the tap), my row in a League > Transactions screenshot (dated by the
row), or a new player in a team page, `/myteam` paste or matchup screenshot.
A new player another team had is taken for a trade (no add) and named in the
reply; more than 4 new players at once is a stale roster, not adds. The same
player within 7 days is one add learned twice. Adds from before the ledger
(Oct 1 2026) have no player id; a Transactions row for a player already on my
roster names one of them.

## Keeping league data fresh (no Yahoo API)
- My roster: Done on recommendations; for anything else (moves the bot didn't
  suggest, IR changes), `/myteam` + paste my Yahoo team page.
- Opponent: `/opp` + paste their Yahoo team page, ideally each Monday.
- Both at once, plus the live score: screenshots of the Yahoo app's Matchup tab
  (`clients/screenshot.read`, `bot/ingest.finish_matchup`). The score is used as
  points so far only on the day it was taken, and only if it was taken before
  that day's first puck (later, today's points can't be told apart).
- Free agents: everyone on an NHL roster minus all known rosters minus `taken`.
  Other teams' pickups are unknown until a transactions screenshot: League >
  Transactions in the app or on the website (whose times are US Eastern), or the
  league chat (dated "hier à 18:48", read against when it was sent; moves sent
  together share the first one's time). `bot/ingest.finish_transactions` applies
  them oldest first, each once: the same team, type and players within 12 h of a
  move already seen is that move (`TX_SAME_MOVE`). It warns when new screenshots
  don't reach back to the last ones seen. A set that reaches back to the moves already seen
  and shows the newest of them (the list's top) makes every roster current as of
  when it was sent (`league.json` `moves_through`); the weekly plan asks for
  Transactions screenshots once that is 2+ days old (`LEAGUE_MOVES_STALE_DAYS`). Then there's the Taken
  button on an add, or `/taken`.
- Standings and the league's matchups: League tab screenshots. Standings
  (`state["standings"]`: W-L-T and points for; the weeks they include are the most
  games any team has played) and All Matchups (`state["league_weeks"]`: the
  week's pairings, each team's score and Yahoo projection) feed the season odds
  (`engine/season.py`, `bot/ingest.finish_standings` / `finish_scoreboard`).
- Waivers: every drop the bot learns of (a Transactions row, a Done tap's drop)
  puts the player on waivers in `state/league.json` (`waivers`): an add of him is
  a claim that plays from 2 days after the drop (assumed from "1 day" waivers;
  verify against the "W (date)" Yahoo shows). Drops seen before 2026-10-01 aren't there.

## Past incidents
| Date | What | Fix |
|---|---|---|
| 2026-09-29 | Two runs started 3 s apart. The second checked out the pre-push commit, handled a Skip tap twice, and crashed on Telegram's "message is not modified"; its state commit then conflicted | Checkout `ref: main`; relabeling buttons is best-effort; Telegram errors carry the reason, not the URL |
| 2026-10-01 | Matchup screenshots of the week's Totals view listed Schenn (dropped that day) without a slot: he was saved to my roster and counted as an add (3 used in week 1). Murashov was missing from them because Nico had dropped him; the repair wrongly put him back, fixed by a second one | Slotless rows are skipped; screenshots showing fewer players than I have keep the missing ones (and say how to record a real drop); a player mine within 30 days isn't a new add (`seen_mine`, cleared by any drop of mine); `state/repairs.py`, each repair once |
| 2026-10-05 | A website Transactions screenshot: three rows each took the next row's player (its team or date unread). Stolarz went on my roster as an add (my 3rd goalie, so no goalie warnings), Nikishin to Gwp, Lindholm to Lazy Lew. Team screenshots then couldn't remove him (14 shown, 15 kept), and Celebrini read twice, first without a slot, cleared every slot | A row is one Yahoo move; moves apply idempotently; adds of players another team holds are refused; duplicate screenshot rows merge their slots; `/notmine`; repair `2026-10-05 stolarz misread` |
| 2026-10-05 | Two runs (19:31, 20:30 UTC) "cancelled" after exactly 15 min without ever getting a GitHub runner (no steps, no logs), so GitHub's failure email; others that evening waited 5-10 min for one. Nothing lost: the relay keeps Telegram updates until a run acks them, and the next run answered | Job limit 30 min (it counted the wait); the `main.py` step keeps a 12-min limit for a hang |
| 2026-10-12 | Löllöt Höntsääjät's team screenshot read "J. ERIKSSONEK" (Joel Eriksson Ek, the space lost), which matched no one: their roster was saved without him, and the plan first offered him as an add, then left him out of their projection | Run-together last names match on whole words with or without an initial; repair `2026-10-12 eriksson ek unread` |
| 2026-10-13 | My team screenshots (Telegram-sized) read no slot for Forsberg and a "C • SJ" line as a player. Forsberg kept his saved BN, which was full, so every slot was cleared ("Too many players in BN"). The evening briefing had already gone out from a stale saved lineup (Pinto at C, Scheifele on the bench) and, anchored there, said bench Scheifele (6.0) for Pinto (5.7) | Position/team lines aren't names; an unread teal badge is a one-wing player's wing; a shown player without a slot whose old one is full takes the one slot left he fits; the briefing counts changes from Start Active, not the saved slots; repair `2026-10-13 forsberg slot unread` |
| 2026-10-15 | Matchup screenshots sent 06:52 Helsinki (23:52 New York), every game of both rosters over: the run dated them Wednesday, after its first puck, so the score was dropped and the reply came from box scores through Tuesday with Wednesday's games still to come ("91-98, win 39%"; Yahoo: 120.05-103.80) | An NHL date ends at its last puck (`bot.common.nhl_date`) for the plan; a screenshot then is the whole day's score when every row shown reads Final or No Game (`ingest.day_shown_over`); the latest stats window refetches hourly; repair `2026-10-15 score after the last puck` |
| 2026-10-17 | Matchup screenshots sent 06:47 Helsinki, every row Final or No Game, read the score right (203.15-196.85, the player rows add up to it), but three "No Game"s (McBain, Stamkos, Nylander) went unread: the game line was looked for 2-3.5 heights below the row's first name box, the opponent's, 2 px taller, and sat exactly 2 below. So the night didn't look over, the score was dropped (through None) and the reply came from box scores still missing Friday's COL-PIT game ("192-170, win 87%") | Each player's game line is measured from his own name line, 1.75-3.5 heights below, and a positions line is never taken for it (every archived matchup screenshot re-read: only statuses changed, all right); repair `2026-10-17 no game unread` |
| 2026-09-29 - 10-01 | No evening briefings. GitHub ran the `*/30` schedule only ~3 times a day (e.g. 15:33, 20:29, 00:06 UTC on Sep 30), never inside the 21:00-23:00 Helsinki window | The relay's Cloudflare crons start the runs; GitHub's cron stays as backup |
| 2026-10-22 | A /week took 11 min, 52 s of it the plan: the run before spent 4 min 12 s installing the headless browser's system libraries (apt; the 4-min limit, so its card probably fell back to the chart), then its dashboard publish waited ~12 min in GitHub's Pages queue, and the workflow-wide concurrency held the next run until that publish was done | Concurrency on the bot's job only (the publish runs on its own); the system libraries installed only when the cached browser can't start |
| 2026-10-22 | The 20:03 plan card read win 45%, the dashboard opened from it 48%: the page was still the 19:41 run's, as that run's publish (`deploy-dashboard`) sat queued in GitHub after the message went out | The live page reads main's `data.json` through GitHub's API too and shows the newer (`site/index.html`, `loadData`) |
| 2026-10-26 | Monday's result said week 4 was lost 221 - 223; Yahoo's final, already saved from Nico's screenshot, was 221.60 - 209.65, a win. The report scored the opponent from box scores with a guessed lineup, 13 pts high | Yahoo's final decides the result when known (the report, the scoreboard's margin, a late screenshot corrects it); repair `2026-10-26 yahoo finals` |
| 2026-10-31 | Sidney Crosby listed as a free agent: Viktorios's team page showed Matthew Tkachuk (Bellova's) and not Crosby, a trade unseen in the transactions; a team page dropped its missing players to the free agents | Repair `2026-10-31 crosby to bellova`; a team page with players of exactly one other team sends its missing players there (`bot/ingest.traded_back`) |
| 2026-11-04 | 19:00 UTC: the relay's `/updates` answered one 500 (Cloudflare's bare error, no reason), so "run failed in updates"; the next run read it fine and nothing was lost (the relay keeps updates until acked). 20:00 UTC: DFO's starting goalies answered 403 (its bot check) once; the data check said "down, using a copy 1 h old" of a copy 31 min old, as fresh as usual. Also seen: stale DFO line charts were never reported (cache renamed `dfo_lines_v2/`, health matched `dfo_lines/`) | The relay is tried 3 times (2 s, 4 s); still down, it's the once-a-day "Instant replies are down" alert, not a failed run; the worker returns its error text (needs `npx wrangler deploy` in `relay/`). A fallback copy is reported only an hour past its max_age, its age in minutes under 1.5 h; 4xx other than 429 aren't retried; health matches `dfo_lines` |
| 2026-11-20 | From the night of Nov 19-20 (the 19:34 UTC run on Nov 19 was right, the copies saved from ~00:20 UTC Nov 20 on hold 100 rows) the NHL stats API answers at most 100 rows a request, whatever `limit` asks (`limit=-1` had returned them all). Check `probe-box`, 06:52 UTC Nov 21: 100 rows of a reported `total` of 4,032 skater rows for Nov 4-21 (and 100 of 5,004 for the settled Oct 15 - Nov 3 window) at every `limit` from -1 to 10,000; `start` paging works. Silent, as the answer looked like data: the Nov 20 06:42 UTC run (a screenshot's) counted 0 of my goalie games (3+ played), put the minimum at 40% and told Nico "Pick up a goalie who plays this week"; Saturday's /week banked 3-0 for Mon-Fri against Yahoo's 149-120, the minimum again "at risk", and projected without the game logs since Nov 4; that evening's ice-time alerts (McCabe, Dach, DeAngelo, ...) read the same rows. The Yahoo score hid it on Nov 20 (skater points came from the screenshot) | Nov 20 (another session): a window fetched with fewer games than its fullest cached copy keeps that copy, reported as "NHL stats" in the data check; Nov 21 the check also runs on what the cache hands back. But at 06:54 UTC Nov 21 that fell back to the copy through Nov 18 (61-81 so far, win 43%: Thursday missing), and it read the short answers as a passing outage, not a cap. Now every stats query (game windows and bios) is paged by `start`, 6 requests at a time in a fixed order, and checked against the `total` the API reports: short, it raises and the fullest copy stands; a cached copy of exactly one page (the truncated ones) is fetched again (`clients/nhl_stats._all_rows`). The same dry run, 06:58 UTC: 149-136 so far, expect 235-212, win 81%, no goalie warning, 36 s. Repair `2026-11-21 stats api one page` clears the box score logged with Thursday's screenshot |
| 2026-11-23 | Nico's League > Standings screenshots after week 8 (13:34 Helsinki) saved 15 of 16 teams, without his own: in Telegram's JPEG, OCR read some rows' record and points for as one line ("4-4-01863.00", "4-4-0:1863.00"), which the standings reader skipped. His highlighted row merged in both screenshots, so the season odds ran without him. Re-reading the originals shrunk to Telegram's size at JPEG quality 60-87 lost 1-3 rows a screenshot, 3-10 at smaller sizes | `clients/screenshot._record_and_points` splits a merged record and points for (one-digit ties, no leading zero on points); the same shrunk copies then read every row. Repair `2026-11-23 week 8 standings` saves all 16 from the screenshots |
| 2026-11-25 | Matchup screenshots 20:40 Helsinki: Samuelsson's row, red with a DTD tag, showed "M. SAMUELSS...". OCR read it (D, BUF, 0.00 of 10.08), but the name matched no one, so he was kept as unseen ("Not in these screenshots, so kept") and his Yahoo row went unarchived. No harm to the roster | A last name cut off matches a player whose last name starts with it, if the initial matches, 4+ letters show and the team read agrees (or he's on the team shown); two who fit stay a "Couldn't place" (`league.parse.match_shown_names`). Re-read: 14 of 14 |
| 2026-11-25 | The same screenshots cut my week-9 odds from 48% to 35%: they re-saved Bellova's roster with Yahoo's positions, and Granlund (saved as C only, behind Crosby and Thomas) now fit LW, +16.9 of their points. `state/positions.json` had known C,LW for days, but the plan reads each team's saved roster, whose positions were those of when it was saved (5 players off in the league) | Every run copies the eligibility Yahoo last showed onto my roster and every saved one, before the plan (`bot.daily.sync_positions`, step "Yahoo positions") |
| 2026-11-10 to 11-25 | 18 red runs in two weeks (6 on Nov 24). 17 were the dashboard publish: `deploy-pages` looked the artifact up ~0.5 s after `upload-pages-artifact` finalized it and GitHub's API listed none yet ("Found 0 artifact(s)"; the artifact was there when checked afterwards). The bot's own work was done and the next publish caught up, but each run went red. The 18th (Nov 25 12:30 UTC) was one "Connection reset by peer" on `getWebhookInfo`, which failed the updates step and the run. Also one "Set up job" failure (Nov 24 19:53, GitHub's side) | Both Pages workflows try the deploy again after 15 s and 60 s; only the last try can fail the job (`tests/test_workflow.py`). Telegram calls that are harmless to repeat (reads, acks, relabels, the webhook) are tried 3 times (2 s, 4 s); a send only when Telegram never got it (connect timeout, 429), so the plan can't arrive twice (`notify/telegram._post`) |
| 2026-11-30 | Nico sent week 9's final against Bellova (04:45 UTC) and then week 10's matchup against Lazy Lew (04:47, 23:47 in New York, Sunday's last puck over; 0 - 0, no team name read). The second was dated by its Eastern calendar day, Sunday, so week 9 and Bellova: Lazy Lew's players were saved as Bellova's, Bellova's 14 became free agents, week 9's final was overwritten by 0 - 0, and the 04:48 plan said to add Tkachuk, Clarke and Sorokin against a one-player Lazy Lew | After Sunday's last puck a matchup is the new week's when the week picker or its players say so (`ingest.shown_team`: the team owning most of the right side); one showing a third team's players changes nothing; the week just played's final is kept as Yahoo's final. Repair `2026-11-30 lazy lew as bellova` puts both rosters, the scores and the plan back |
| 2026-12-07 | Week 11's matchup screenshots showed Pastasauce's Sherwood in their IR slot (read correctly), but other teams' slots were all cleared when saved ("they set their best lineup"), IR too, so he was projected for 16.7 points he can't score: the bot had Pastasauce at 251, Yahoo 221 | Other teams keep an IR or IR+ slot as read (`ingest.other_teams_lineup`, matchups and pasted team pages); repair `2026-12-07 sherwood in ir`. The forecast went from 213-251 (win 27%) to 215-232 (36%) |
| 2026-12-07 | Transactions screenshot: Vanilla Thunder's 19:30 add/drop read as "l. Nabokov" (capital I as a lowercase l) for Michael DiPietro. DiPietro's drop was applied, the add matched no player, so Ilya Nabokov (COL, G) stayed a free agent the plan could suggest | A one-letter initial "l" or "i" tries the other when the one read names no one (`league/parse.OCR_INITIALS`); repair `2026-12-07 nabokov to vanilla thunder` |
| 2026-12-20 | Transactions screenshot: Bellova's 11:15 add/drop read as "l.Nabokov" (no space after the dot) for Mike Matheson. The drop was applied, the add read as one word and matched no player, so Ilya Nabokov stayed a free agent again | A one-word name starting with an initial and a dot is split there (`league/parse.INITIAL_RUN_ON`, since 2026-12-28 `clients/names._DOT_RUN_ON`); repair `2026-12-20 nabokov to bellova` |
| 2026-12-21 | Transactions screenshot (the website, full names): Bellova's 10:00 add/drop read as Semyon Varlamov for "llya Nabokov" (a capital I read as l in the full first name). The add was applied, the drop matched no player, so Nabokov stayed on Bellova | A full first name starting with l or i is tried with the other letter when the one read names no one (`league/parse.py`, `OCR_INITIALS`); repair `2026-12-21 nabokov off bellova` |
| 2026-12-22 | League chat screenshot: "HC Bulju dropped Daniil Tarasov" (03:30) read as "Danil Tarasov" (also on Nov 5), no player by that name, so he stayed on HC Bulju. Every archived screenshot's names (458) run through the matcher found one more roster left wrong: Randy's Nov 18 drop of "Jacob Middleton" (the NHL's Jake) | A full first name one letter off matches when the last name and position agree and only one player fits (`league/parse._one_letter_off`); aliases for Jacob Middleton and Thomas Novak (`clients/names.py`). The archive re-run changes those three names only. Repairs `2026-12-22 tarasov off hc bulju`, `2026-12-22 middleton off randy` |
| 2026-12-18 to 12-22 | The root cause of the Dec 18 stats API failure: not an outage. The API now refuses any query not written the way nhl.com writes its own, with the rule broken in brackets: ranges closed at both ends, conditions in alphabetical order, the last date with 23:59:59, a sort in JSON without spaces. Other projects report the same since ~Dec 16-18; with the 100-row pages of Nov 20 it's the second tightening in a month, unannounced. Found on the way: sorted by `playerId` alone, pages gave the right count with 6-10 of 1,944 rows twice and as many missing; the NHL's shift charts are empty for some games (all sampled of Nov 15 and Dec 10), which the box-score fallback saved for good as 0 power-play time (none of the games it had rebuilt); a window's copy saved before its last night would have stood all season had the API been down as it settled; one unreadable game dropped every rebuilt game, unsaid; the Actions cache was the only copy of past seasons, and a cold rebuild (10+ min) nears the run's 12-min limit | Queries in the accepted form, `playerId, gameId` as the sort and every row checked distinct; unknown power-play time is the player's usual share, not 0; a settled copy must date from after its last night; games fail one by one and the data check counts the missing; settled windows archived in the private data repo and restored from it. Checked: the fallback against the API's own rows for Dec 18-20 (936 skater games, 56 goalie games), every scored stat equal; cache emptied and API refused, both seasons (68,397 skater and 4,015 goalie games) came back in 17 s with no stat different |
| 2026-12-28 | League chat screenshot: "Vanilla Thunder added Brock Boeser" (17:57), read right, wasn't applied: the bot still had him on Bottom three, whose drop was in no screenshot, and an add of a player another team holds is taken for a misread | Repair `2026-12-28 boeser to vanilla thunder`. The rule stays (it guards against the 2026-10-05 row mix-ups) |
| 2026-12-28 | League chat screenshot: "T.J. Hughes" read as "T.J.Hughes" (no space): the split for "l.Nabokov" cut it after the first initial ("T. J.Hughes"), which named no one. Viktorios' drop, applied from an earlier screenshot, was read as a new move that couldn't be placed | A dot running into a word gets its space back in every name (`clients/names._DOT_RUN_ON`), so the move is also known as one already seen. No repair: he was already off Viktorios |

## Calendar assumptions to verify
- Week 19 = Feb 1-14 2027 (the double week): confirmed in Yahoo 2026-10-01. Still to check
  (Yahoo's settings or help): do the weekly add limit and the goalie minimum apply per
  calendar week or per matchup in week 19?
- Playoff opponents (weeks 24-26) must be named with `/opp Team Name`.
