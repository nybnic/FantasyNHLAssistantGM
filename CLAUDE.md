# Fantasy NHL Assistant GM

A Telegram bot for one Yahoo H2H points league ("Not for everyone!", 16 teams).
The owner, Nico, manages "Nico's Groovy Team". **The goal is winning weekly
head-to-head matchups** (then the playoffs and the title), not maximizing season
points. The bot's edge over data sites is the decision: it plays out every night
of this week's matchup and the next two, values every add/drop in win
probability, and sends **one plan**: which move, on which day, and why.

Runs on GitHub Actions every 30 min, 09-21 UTC, and 30 and 15 min before midnight Pacific (plus
on each Telegram message via the Cloudflare relay). Notify-only: there is no Yahoo API access, so Nico makes
every move in Yahoo, and the bot learns about them from Done/Taken/Skip taps and
Yahoo screenshots (team pages, matchups, transactions from the app, website or
league chat) or pasted pages.

## How a plan run works (start here)
inputs -> **Board** -> rule -> views. Direction and history: `docs/plan-2026-10-09.md`,
`docs/model-overview.pdf` (the model in 5 slides, `docs/model-overview.html`).
1. **Inputs** (`bot/weekly.week_inputs`): rosters by day, projections (`model/`), the
   NHL schedule, availability, the add budget, Yahoo's live score from screenshots.
2. **Every move valued** (`engine/matchup.candidate_moves`) in **win-pts** (1 = 0.01
   expected weekly wins): change in P(win) this week + in weeks +1 and +2 against
   their real opponents (`week_ahead`) + later points x a typical week's worth of a
   point: every day left in the season, each x the odds the add is still mine then
   (`engine/tenure.py`, by where he'd sit on my roster; Nico, 2026-10-23). Each night
   is re-solved with the best lineup (C2 LW2 RW2 D4 G2), so a game on a night the slot
   is full counts zero. Players in IR slots coming back are mixed
   in (`ir_returns`), and projected missed games cost only the edge over a streamer
   (`matchup.durability`).
3. **The add price** (`engine/addprice.pacing_price`): the win-pts an add must buy, 12 at an
   even pace x (even pace / the pace the adds left allow)^2, so the 36 adds last (6 kept for
   the playoffs, at most 2 a week). It moves only when adds are made or saved (Nico, 2026-10-22).
4. **The plan** (`engine/plan.py`): `compose` (best first, no shared add or drop; a
   keeper that does nothing this week waits for Monday only if another move can use
   this week's slot), `time_moves` (the exact day: the drop's games first, the add in
   before his; else the earliest, as waiting risks a claim), `starter_conditions` (a goalie add
   worth it only if he starts tonight waits for his team's confirmation; DailyFaceoff's starters are
   read fresh every run 19-22 local, `bot/goalie_news.py`, and any news re-weighs the plan quietly), `decide` (the plan Nico
   has seen stays unless a move can't be made or a new one is 0.02 wins better).
5. **The Board** (`bot/board.py`, `state/board.json`): everything one plan run computed,
   every move with its status (plan / passes / fails) and why. `explain_week` prints it.
6. **Views**: `bot/messages.py` (the plan in 4-6 lines; a card per move on its day,
   once; a screenshot gets the score or the change), `site/data.json` + `site/index.html`
   (the dashboard, night style, six tabs: Today = the odds, the plan, the race, why the win %, the nights, the weeks
   ahead; Matchup = player by player, points by stat; Moves = the top moves, every move, the budget; Schedule = my
   lineup night by night for this week and the next two, with the plan or as is, then every team's games, then the
   playoff schedule (weeks 24-26, games and off-nights per team, `report.playoff_view`); Season = the expected share of the prize pool (1st after the regular season, champion, runner-up, third:
   `season.simulate`) and the all-play record with its luck (`season.all_play`), the projected final standings of all 16 teams (`season.standings_table`), the week's trade market, my roster
   in the playoff weeks against its typical week (light schedules, for the trade deadline, `report.playoff_roster_view`),
   every week left with current rosters (win %, lineup games both sides), and each playoff week's possible opponents with the
   odds of meeting them (`season.playoff_opponents`), `weekly.rest_of_season`; Watch =
   the breakout watch; a tap-open sheet per player and per move; the Board's `teams`/`players` from `engine/report.py`),
   its `?card` view screenshotted for Telegram (`notify/snapshot.py`; `?card=move&key=` is each move's card,
   sent with its Done/Taken/Skip and a "Why?" link to its sheet, `#move=KEY`; `?card=result` is Monday's).
   When: Monday and Wednesday noon, daily in the half hour before Yahoo's day turns (midnight
   Pacific), and `/week` = the full plan; a screenshot or
   Taken/Skip tap = a check; once an evening = silent unless the plan changed.
7. **The breakout watch** (`bot/watch.py`), every run: a free agent whose role just changed (a goalie
   whose teammates are hurt, a DFO promotion, an ice-time jump) gets one message with the plan's verdict
   (a promotion alone only at half the add price or more; the rest are listed on the dashboard).
8. **The trade market** (`bot/daily.trade_market_step`, `engine/trade.market`), Tuesdays from noon until the
   deadline (3 Mar 2027), and on `/market`: the trades worth proposing (/trade's screen: 1+ pts a week for me, not a loss to them by how
   the players feel), my skaters scoring over their projection (sell high) and others' under it (buy low), each with
   his playoff games, and swaps at about equal value that get more playoff games, valued in the prize pool; one message, kept in the ledger (`trade_market`) and on the Season tab.

## Map
| Path | What lives there |
|---|---|
| `main.py` | Entry point: the run, step by step (each isolated), and the failure alert |
| `bot/` | The steps: `ingest.py` (Telegram taps, commands incl. `/why`, screenshots, Transactions), `weekly.py` (the plan run: inputs, search, keeping it, the plan check; results, Monday's report, dashboard data), `board.py` (the Board), `messages.py` (the plan's words), `daily.py` (briefing, /trade, the Tuesday trade market, data check), `watch.py` (the breakout watch: free agents whose role just changed), `goalie_news.py` (tonight's starters, 19-22 local), `common.py` (outbox, dates, free agents) |
| `config/league.py` | **Single source of league rules**: scoring, slots, add limits, schedule (every regular-season opponent), calendar |
| `model/` | Projections: skater xFP, goalie per-start model, team ratings. See `model/CLAUDE.md` (evidence table) |
| `engine/` | Decisions: `matchup.py` (the week, every move's value), `plan.py` (the plan), `addprice.py`, `lineup.py`, `availability.py`, `ir.py`, `season.py`, `trade.py`. See `engine/CLAUDE.md` (how the plan works, **the decision log**, judgment calls) |
| `league/` | Rosters: mine (`roster.py`), other teams (`teams.py`), Yahoo text parser, fantasy weeks |
| `clients/` | Data: NHL APIs (the stats API's game rows rebuilt from box scores when it fails, `nhl_gamecenter.py`), DailyFaceoff (lines, goalies, projections), disk cache, screenshot OCR |
| `notify/` | `telegram.py` (Bot API calls), `snapshot.py` (the dashboard card as the plan's image, headless Chromium), `charts.py` (matplotlib: the result chart, and the fallback image) |
| `state/` | Bot-owned JSON, committed by every run: roster, league, `ledger.json` (the season's record: adds, taps, league moves, results, forecasts), `gm_state.json` (run bookkeeping, incl. `plan`: the plan Nico has seen), `board.json` (the latest plan). One dict in memory (`state/gm_state.py`) |
| `scripts/` | Tools: explain_week, backtests and calibration checks, seeding, render_slides |
| `site/` | The dashboard: `index.html` (ours; `?card` is the Telegram image), `data.json` (written by each plan run), on GitHub Pages: https://nybnic.github.io/FantasyNHLAssistantGM/ |
| `relay/` | Cloudflare Worker for instant Telegram replies |
| `docs/league-rules.md` | Full scoring and league rules, worked examples, where the points come from |
| `docs/operations.md` | Runtime, secrets, state ownership, past incidents |
| `docs/data.md` | What Nico sends, what's fetched, what's stored where, and what uses it |
| `docs/design.md` | How the bot looks: the vocabulary, palette, type, components, Telegram cards, dashboard tabs, checks |
| `docs/roadmap.md` | Prioritized backlog and the log of what was done. Start a session here |
| `docs/video/` | The explainer video for someone new to fantasy hockey (`assistant-gm.mp4`, 2 min, vertical, made-up team names), from `video.html` (a GSAP timeline) by `render.py` |

## Commands
```bash
python -m pytest                                  # all tests (fast, offline)
python main.py --dry-run --force                  # tonight's lineup + this week's plan, sends nothing (~1 min)
python main.py --dry-run --force --now 2026-10-09T06:50:07+00:00   # as of a moment (repeatable comparisons)
python main.py --dry-run --report 1               # week 1's result report (so far, if unfinished)
python main.py --dry-run --trade "Knight for Bouchard"   # what /trade would reply
python main.py --dry-run --trade-market          # the week's trade market (sent Tuesdays from noon until the deadline)
python -m scripts.explain_week                    # the Board: every move weighed, its parts, status and why (--add NAME, --ir NAME, --player NAME, --rate "NAME=4.4": a what-if rate)
python -m scripts.scorecard                       # the scoreboard (moves since the draft vs the drafted roster, by week), then each add suggestion
python -m scripts.check_forecasts                 # every team's week against our forecast: level, spread, streaming, team effects (offline)
python -m scripts.compare_yahoo paste.txt         # Yahoo projections vs ours, stat by stat
python -m scripts.backtest                        # model accuracy (--season, --horizon)
python -m scripts.check_sigma                     # do projected margins come true? (--ahead 1|2, --season 20242025)
python -m scripts.check_gaps                      # do fringe players' projected gaps come true? by horizon
python -m scripts.check_form                      # do early-season results count enough? (SKATER_K)
python -m scripts.check_promotion --archive ../FantasyNHLAssistantGM-data   # do DFO line / PP1 promotions beat the projection? (--days 7 28)
python -m scripts.backtest --role-jump           # after a box-score ice-time jump: the role now, a faster role, a fitted shift (--horizon)
python -m scripts.check_variance                  # is a skater's game spread his own or 2.5 x xFP? (team-week sigma)
python -m scripts.check_playoff_schedule          # does a playoff-schedule edge seen at the deadline come true? (past seasons)
python -m scripts.playoff_trades                  # equal value now, more playoff games: every swap, in points and the prize pool
python -m scripts.replay                          # 2025-26 replayed under rule variants, in wins (--leagues 8 --price 0)
python -m scripts.sim_add_policy                  # the add price vs the old rule, simulated seasons
python -m scripts.fit_absence                     # how fast absent players return (availability curves)
python -m scripts.check_news_return --archive ../FantasyNHLAssistantGM-data   # do players return when their injury news says? (vs news_back)
python -m scripts.sim_goalies                     # two goalies or three: 2025-26 replayed under each policy
python -m scripts.third_goalie                    # a third goalie for a skater, every week left on the real schedule (--goalie NAME --drop NAME)
python -m scripts.check_goalie_min                # does P(goalie minimum) come true? old top-2 rule vs fill-in (--season, --goalies, --live)
python -m scripts.check_preseason --archive ../FantasyNHLAssistantGM-data   # DFO's preseason projections vs the season: blend weight, durability, newcomers
python -m scripts.check_claims                    # how fast other teams claim free agents (by rank, goalies, the plan's picks): the cost of waiting
python -m scripts.check_sigma --decompose         # why projected margins shrink: games vs rates, goalie starts, availability, streamers
python -m scripts.backtest --environment          # a league-wide factor per stat (no gain, 2026-12-09); --shooting: goals from shots x SH%
python -m scripts.check_goalie_return             # start shares after a goalie missed games, and for stand-ins with no projection
python -m scripts.fit_goalie_starts               # who starts next: last result, back-to-backs
python -m scripts.check_back_to_back              # a back-to-back's second night: the first night's odds carried in, or shares alone
python -m scripts.check_goalie_back               # an injured goalie's return: his starts taken from his teammates, or not
python -m scripts.check_goalie_earlier            # do a goalie's starts before the last 10 say who starts next? (EARLIER_WEIGHT; box scores once, ~7 min)
python -m scripts.depth                           # every team's depth by slot, needs, spares, 1-for-1s both sides gain (offline)
python -m scripts.render_slides --png data/charts/slides   # docs/model-overview.pdf from its HTML
python docs/video/render.py                     # the explainer video -> data/charts/video.mp4 (~17 min; --stills 12,70 to check a change)
python -m scripts.snapshots                     # every card and dashboard tab at a phone's width -> data/charts/snapshots/
python -m scripts.make_icons                    # the dashboard's home-screen icons (site/icon-*.png)
python -m scripts.rest_of_season                # every week left, current rosters: win %, games, playoff opponents (--json)
```
A dry run writes `data/charts/` (the charts, `board.json`, `data.json` and a copy of the
dashboard). Preview it: `python -m http.server 8765 --directory data/charts` (the
`dashboard-preview` entry in the local, untracked `.claude/launch.json`). The Telegram card and the slides
need Playwright's Chromium locally: `pip install -r requirements.txt` then
`python -m playwright install chromium` (without it the card falls back to matplotlib;
CI installs it, cached). Live runs need network; first runs fill `data/cache/`.

## Rules
- **Evidence over intuition.** A model constant is either backtested (fit on one
  season, checked on the next) or labeled a judgment call in its comment. Report
  numbers, and say plainly when something is untested. Before arguing about a
  recommendation, decompose it (`explain_week`, or project the move's parts):
  Kelly for Samuelsson read +40 until it turned out 70% rested on one untested input.
- **Engine freeze (Nico, 2026-10-21).** A change to how moves are valued or the plan is
  chosen (`engine/matchup.py`, `plan.py`, `addprice.py`, `availability.py`, `model/`) ships
  only with its evidence: a replay (`scripts/replay.py`) or backtest that gains more than
  2 SE, or a calibration on logged weeks (`check_sigma`, `check_gaps`, `check_forecasts`).
  Exempt: bug fixes (the code doesn't do what a logged decision says), input fixes
  (misreads, a data source), and wording. A question about one recommendation ("why
  Pinto?") is answered with `/why` or `explain_week`; if it points at a rule, it goes to
  the roadmap's "Questions for the replay" and is tested in a batch, not patched in the
  session that raised it. Whether the engine works is read off the scoreboard (Monday's
  result: the moves since the draft, in points and wins), not off single weeks.
- **Settled decisions live in the decision log** (`engine/CLAUDE.md`). Don't reopen
  them without new evidence. Add an entry when Nico makes a call.
- **State is bot-owned.** `state/*.json` changes on every run, so run
  `git pull --rebase` before committing, and never hand-edit state while a
  run may be in flight (runs are serialized; repairs go in `state/repairs.py`).
- **Public repo.** No secrets, and no third-party data files (Yahoo exports,
  projection snapshots stay gitignored). One approved exception (Nico,
  2026-10-01): Yahoo position eligibility only, in `state/positions.json`
  (`scripts/seed_positions.py`). Third-party data we need to keep (DFO line charts)
  goes to the private `nybnic/FantasyNHLAssistantGM-data` (Nico, 2026-10-03),
  as do the per-player Yahoo projections read from matchup screenshots (Nico, 2026-10-03).
  Error text must never contain the bot token.
- **Deploy = push to `main`.** The workflow runs from `main`. Nico has approved
  this flow: implement, run tests, dry run, then commit and push. Ask before
  destructive git (deleting branches or tags, force-push).
- **Telegram messages are for a phone.** Lead with the action and its exact day
  ("Fri 9 Oct (today): X for Y"), keep the plan to a few lines, every message links the
  dashboard (a "Dashboard" button, `notify/telegram.py`), give numbers with
  context ("win 16% -> 22%", "+11 win-pts against the 10 an add costs"). One plan,
  stable: never resend what was sent; a change says why. Words live in
  `bot/messages.py` only, so the message, the card and the dashboard can't disagree.
- **Yahoo's screenshots are the main source of the actual score** (Nico, 2026-11-21). The
  week's latest matchup screenshot sets the banked points of the days it covers, whatever day
  it was taken; box scores (NHL stats API) only fill the nights since, and say nothing when
  Yahoo has spoken. When they disagree, Yahoo is right.
- **Data from chat becomes data files.** When Nico pastes league data
  (screenshots, Yahoo pages), save it under `data/league/` or `state/`, not
  just in the conversation.

## Definition of done
1. Tests pass, with new behavior covered by a test.
2. A dry run (or `explain_week`) shows the real output, and it has been sanity-checked.
3. `docs/roadmap.md` is updated (its log too), plus the decision log if a rule changed.
4. The work is committed with a message that says why, and pushed.

## Where things stand (2026-10-09)
- Done: steps 1-4 of `docs/plan-2026-10-09.md` (the Board and ledger; weeks ahead vs real
  opponents and calibrated margins; the coherent, committed plan and short messages; the
  dashboard and its Telegram card), plus exact days, IR returns in every move, and
  durability over replacement (after Nico's review of the slides).
- Step 5, the replay harness: built (`python -m scripts.replay`, ~35 min for 8 leagues on 4
  cores). First results (`engine/CLAUDE.md`, "Replayed"): `KEEP_RAMP`, `STREAMING_SPOTS` and
  `LONG_RUN_DISCOUNT` don't matter. Next on it: `plan.CHANGE_MARGIN` 0.02, keepers waiting for
  Wednesday, more weight on later points, the add price.
- Untested, and labeled so: durability (DFO projected GP, not archived), the 0.02 change margin, opponents streaming (frozen rosters). The add price's
  logged pools for weeks 1-2 predate the 2026-10-09 valuation changes (recalibrate
  mid-November). IR stashes don't see the others' returns. A plan run takes ~1 min locally.
- 2026-10-21: the scoreboard (Monday's result: the moves since the draft vs the drafted roster), `/why`,
  the engine freeze; opponent streaming tested on weeks 1-3 and not modeled (no effect).
- Calibration so far: projected team margins come true at 0.80 (0.75 / 0.70 one and two
  weeks ahead); fringe players' per-game gaps at 1.02 now, ~0.75 by week 20 (both seasons).

## League facts worth knowing without reading code
Full rules: `docs/league-rules.md` (kept in sync with `config/league.py` by a test).
- Peripherals are about half of skater scoring: shots 0.5, hits 0.6, blocks 0.8,
  faceoffs 0.1. Blocks are the biggest single source for defensemen (27%).
- 12 starters (C2 LW2 RW2 D4 G2) + 2 bench + IR + IR+. Max 2 adds/week, 36/season:
  the season budget binds (~1.6 a week after the 6 kept for the playoffs), not the weekly cap.
- A goalie minimum of 3 games/week, or **all goalie points that week are zeroed**.
- Weeks run Mon-Sun (NHL dates). Week 1 was Sep 29 - Oct 4 2026. Week 19 is
  the double week (Feb 1-14 2027, confirmed in Yahoo). A move's day is an NHL date:
  in Helsinki, during that day, before the evening's games.
  The plan's date turns to the next one at the day's last puck (`bot.common.nhl_date`),
  not at Eastern midnight (07:00 Helsinki).

## Working here (this machine)
- Windows; the Bash tool is Git Bash. Its heredocs turn `\n` inside Python strings into
  real newlines: write multi-line edit scripts to a file with the Write tool instead.
- Scratch scripts that import the project need `PYTHONPATH=.` (or run as `python -m scripts.x`).
- `clients.names.normalize_name` drops digits ("Hurt 0" -> "hurt"): mind it in test fixtures.

## Working from a cloud session (Nico on his phone)
- Since 2026-12-06 the Default cloud environment allows the NHL APIs (api-web.nhle.com, api.nhle.com),
  DailyFaceoff (www.dailyfaceoff.com) and 5v5hockey.com (Nico), so `explain_week` and dry runs work
  here (`pip install -r requirements.txt` first; a first run fills `data/cache/`, ~5 min). Other hosts
  are still blocked: don't retry one the proxy refuses, use the alternatives:
  - The latest plan run's output is committed: `state/board.json`, `site/data.json`,
    `state/*.json` (`git pull` first, a run may have just pushed).
  - The **Check** workflow (`.github/workflows/check.yml`) runs `explain-week`, `dry-run`, `trade`,
    `schedule`, ... on GitHub (`docs/operations.md`).
  - The private data repo (DFO archive) can be attached read-only and cloned next to this one
    (`scripts/check_news_return.py --archive`).
  - Tests run offline (`python -m pytest`).
