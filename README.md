# Fantasy NHL Assistant GM

A free background assistant for a 16-team Yahoo H2H points league ("Not for
everyone!"). It does the daily analysis and messages you on Telegram only
when there's something worth doing, so you don't have to check your roster
every day. It never touches Yahoo itself: you make the moves.

## How it decides

Every decision is scored in one currency: **expected fantasy points (xFP)**.

- **Skaters:** projected stats per game = skill (per-minute rates for every
  scoring stat, blending past seasons, DailyFaceoff's preseason projections
  and this season) x role (ice time, weighted toward recent games, so line
  and power-play changes show up within days). Past seasons are aged:
  young players improve and veterans decline (fit on 2024-25, checked on
  2025-26). Backtested on 2025-26: lower
  error than season-to-date or "last 10 games" (`python -m scripts.backtest`).
- **Goalies:** getting the start is worth ~10x more than the matchup, so
  start odds come first (DailyFaceoff confirmations, else recent start
  share with back-to-back logic), then a matchup model (team strength,
  opponent, home ice).
- **Tonight's lineup:** an exact optimizer over Yahoo position eligibility,
  counting only players who play tonight, discounted for injuries and
  game-time decisions (DailyFaceoff line charts).

## What you get

- **Evening briefing** between 19:30 and 20:30 Finland time (earlier only if
  a game starts within the hour): the lineup changes worth making tonight, with the
  expected point gain. Sent only if a change is worth at least 0.5 points.
  At most one follow-up if new information (goalie confirmation, injury)
  makes a clearly better lineup. Nothing is sent 23:00-08:00.
- **Done / Skip buttons.** Tap Done after you've made the change in Yahoo -
  that's how the assistant knows your lineup (no Yahoo API access).
- **The plan** at noon on each fantasy week's first day and again on its
  Wednesday (or any time with `/week`), a few lines: the score and your chance
  of winning, what to do and when ("Today: Kelly for Samuelsson", "Mon 12:
  ..."), the week's best stream if it isn't in the plan and why not, your odds
  in the next two weeks, the add budget. Each move comes as its own message
  with Done, Other drop, Taken and Skip buttons, once, on its day. A screenshot
  gets a one-line reply (the score, or what changed); the evening check speaks
  only if the plan changed, and says why.

  Every add is valued in **win-pts** (percentage points of a weekly win): what
  it does to this week's win odds and to the next two weeks' against their
  real opponents, plus its later points at what a point is worth in a typical
  week. It's made when that beats the **add price**: 12 win-pts when adds go
  at an even pace (30 over the 23 regular-season weeks, 6 kept for the
  playoffs), lower when you've saved adds, higher when you've spent ahead of
  pace (squared), at most 2 a week. The price moves only when adds are made or
  saved; a close week with good moves gets 2 adds and a lopsided one none
  through the moves' values. The plan is one coherent set (no two moves share a player); a keeper
  that adds nothing now waits for Monday only if another move can use this
  week's add. Once you've seen it, the plan changes only when a move can't be
  made or a new one is clearly better (2 win-pts). Your streaming
  spots (the 3 skaters nearest waiver level, plus your weakest goalie) are
  valued only for the ~3 weeks a streamer stays, not the season.
  An injured free agent worth holding can be stashed straight into an empty
  IR slot: no drop until he's back.
  `python -m scripts.explain_week` shows every candidate with its value and
  verdict. In the chat, `/why Name` (or `/why Pospisil for Larsson`) answers
  from the latest plan: his best move's value this week, the next two weeks
  and later, in expected wins, against what an add needs.
- Monday's result checks each move once its first three weeks are over: the
  week played again with that one swap undone, in points and wins, against
  what the plan forecast for it. One more line compares the season with
  keeping the drafted roster (`python -m scripts.scorecard` lists it all).
- `/opp`, then paste your opponent's Yahoo team page (any copy works), to
  refresh their roster. Other teams start from the draft results.
  `/taken Name` tells the bot that a suggested free agent has been taken.
- `/trade Knight for Bouchard` (or `Knight, Tuch for Makar`) judges a trade:
  points per week for you and for them over the 6 weeks after it clears,
  with open spots filled from free agents and at least two goalies kept, plus
  both rosters' F/D/G balance. `/trade` alone suggests 3-4 trades the other
  manager could plausibly accept (takes about half a minute).
- `/market` sends the trade market now (it also goes out Tuesdays from noon until
  the deadline): trades worth proposing, swaps at about equal value that get more
  fantasy-playoff games (valued in the prize pool), sell high and buy low (~2 min).
- `/roster` in the chat shows the roster it thinks you have. If it's wrong,
  send screenshots of the Yahoo app's Team tab (scroll so every player is in
  one of them; overlap is fine), or `/myteam` and paste the page's text. It
  replaces your roster and slots and replies with what changed. Screenshots
  are read with free offline OCR; if a set looks incomplete it asks for the
  rest, or `/save` keeps what it read. `/opp` takes screenshots too.
- Free agents carry Yahoo's position eligibility (seeded from a Yahoo export,
  then updated from every screenshot), so a streamer is slotted the way Yahoo
  would let you.
- **Transactions screenshots** keep every roster current: League > Transactions
  in the app or on the website, or the league chat's "Gwp added ..." messages.
  The bot applies each team's adds, drops and trades (each once, even when
  screenshots overlap or show the same move in two places), and warns if new
  ones don't reach back to the last it saw. An add
  recommendation also has a **Taken** button: one tap and the bot suggests
  the next best.
- **Matchup screenshots** are the quickest update: screenshots of the Yahoo
  app's Matchup tab (scrolled through) refresh your roster and slots, your
  opponent's roster and the live score at once, then the bot replans the week.
  Taken before the day's first puck, Yahoo's score replaces the bot's own
  box-score tally. Ideal on Monday and again mid-week.
- **Standings and All Matchups screenshots** (League tab) feed the season
  odds in the plan (playoffs, title, how much this week's win matters): the
  real W-L-T and points for, and this week's pairings. Monday, with the
  Transactions screenshot, is enough.
- If a run fails, you get one alert that day.

The plan message comes with one image, a card of the dashboard: the score,
the plan, this week and the next two, and the lineup games left night by night,
yours against theirs. The dashboard itself (GitHub Pages, rebuilt with every
plan) adds what each top move is worth (this week, the next two, later, against
the add price), the schedule grid for this week and next (who starts, open
slots, the best streamer per position), every move weighed, and the add budget.

Coming next: see `docs/roadmap.md`.

## Setup

1. **Telegram bot:** message [@BotFather](https://t.me/BotFather), send
   `/newbot`, and keep the token. Send your bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` to find your chat id.
2. **GitHub secrets** (Settings -> Secrets and variables -> Actions):
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
3. **Your roster:** list your players in a text file, one per line (see
   `scripts/seed_roster.py` for the format), then:
   ```bash
   python -m scripts.seed_roster my_team.txt
   ```
   Commit `state/roster.json`. The first briefing lists a full lineup; tap
   Done once it matches Yahoo, and from then on you only get changes.
4. **The league:** every team's roster (Yahoo's draft results, one
   `[Team name]` line before each team) and your schedule
   (`SCHEDULE` in `config/league.py`):
   ```bash
   python -m scripts.seed_league data/league/draft_2026.txt
   ```
   Commit `state/league.json`. Free agents are everyone on an NHL roster
   who isn't on one of these teams.
5. The workflow `.github/workflows/assistant_gm.yml` runs every 30 minutes
   during the afternoon and evening, and commits its state back to the repo.

### Instant replies (optional)

Without this, the bot reads your messages at the next half-hourly run. With
it, a free Cloudflare Worker (`relay/`) receives each message as Telegram's
webhook, queues it, and starts the workflow at once: replies in about half a
minute, any time of day. Messages wait in the queue until a run has read them,
so a failed or cancelled run loses nothing.

1. `cd relay && npm install && npx wrangler login` (free Cloudflare account).
2. `npx wrangler d1 create assistant-gm-relay`, put the printed
   `database_id` in `relay/wrangler.toml`, then
   `npx wrangler d1 execute assistant-gm-relay --remote --file schema.sql`.
3. A GitHub fine-grained token for this repo only, with **Actions: Read and
   write** (github.com -> Settings -> Developer settings -> Fine-grained
   tokens): `npx wrangler secret put GITHUB_TOKEN`. In Windows PowerShell,
   where Ctrl+V may not paste, type `Get-Clipboard | npx wrangler secret put
   GITHUB_TOKEN` first, then copy the token, then press Enter.
4. Two random secrets, the same value in Cloudflare and GitHub:
   `WEBHOOK_SECRET` (GitHub name `TELEGRAM_WEBHOOK_SECRET`) and `RELAY_TOKEN`.
5. `npx wrangler deploy`, and set the GitHub secret `RELAY_URL` to the
   printed `https://assistant-gm-relay.<you>.workers.dev`.

The next run points Telegram's webhook at the relay. If instant replies stop
working (e.g. the GitHub token expired: renew it and repeat step 3), you get
one alert a day and messages are still read at the half-hourly runs. To go
back to polling, delete the `RELAY_URL` secret: the next run removes the
webhook.

## Local use

```bash
pip install -r requirements.txt
python -m pytest
python main.py --dry-run --force                                   # tonight's plan, sends nothing
python main.py --dry-run --force --now 2026-01-17T18:00:00+02:00    # replay a past night
python -m scripts.xfp_table                                       # current xFP for every skater
python -m scripts.explain_week                                    # every add/drop this week's plan weighed
python -m scripts.compare_yahoo paste.txt                         # a copied Yahoo player list vs our projections
```

## Data sources (all free)

- NHL APIs: schedule, rosters, game-level stats.
- DailyFaceoff: starting goalies, line charts and injuries, and the
  customizable projections (powered by 5v5hockey). These are unofficial
  pages; each fails soft, so a change on their side degrades one signal
  instead of breaking a run.

No Yahoo API: Yahoo's Fantasy Sports API now needs manual approval, so the
assistant never reads or writes Yahoo. It learns your roster from
`scripts/seed_roster.py` and your Done taps (`league/roster.py` is the one
place that would change if API access were ever added).
