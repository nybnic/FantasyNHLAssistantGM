# model/: projections

Everything is in one currency: **expected fantasy points (xFP)**, per game for
skaters and per start for goalies. `context.build(date)` loads all data once per
run. `ModelContext.skater()` and `.goalie_start()` are what the engines call.

## How a skater is projected (`projections.py`)
1. **History prior:** the last 3 seasons (weights 1 / 0.6 / 0.35), as per-TOI
   rates, regressed toward the position average (20 games).
2. **Aged:** rates are scaled by `AGE_CURVES` (F peak 26, D peak 23.5).
3. **Blended 50/50 with DailyFaceoff's preseason projection**
   (`PROJECTION_WEIGHT`). A player with no NHL history takes DFO whole.
   DFO has no PP ice time: his PP time is the one at which DFO's PP points come at
   the position's average PP rate (since 2026-10-14; before, a fringe player's few
   PP seconds, which made rookies on PP1 2-3x any real PP scorer: Kantserov 0.64 PP pts a game).
4. **In-season:** Bayesian update per stat (`SKATER_K` = games of prior evidence)
   times role = recency-weighted TOI (half-life 6 games).

Goalies: per start, the matchup model in `games.py` (team strength, opponent,
home ice, the goalie's regressed save %). A start matters about 10x more than the
matchup, so start odds live in `engine/availability.py`.

## Evidence (keep this table current)
| Claim | Evidence |
|---|---|
| Skater model beats naive baselines | Backtest 2025-26, 7,910 player-weeks: MAE 1.595 vs 1.669 season-to-date, 1.797 last-10; pairwise 63.9% |
| `SKATER_K` doubled | Backtest: flat optimum at 2-3x the original |
| Early-season results are weighed right (`scripts/check_form.py`, Check: check-form, 2026-10-26; Nico: Evangelista 5.5 a game in 8 games, projected 4.3) | Weeks 3-10, skaters with 5+ games, history-only priors: slope of the miss ahead on form so far (results a game - the preseason projection), within Monday, SE clustered by player, 2024-25 / 2025-26. All: next week +0.035 (0.026) / +0.007 (0.031), 4 weeks +0.009 / -0.007, 12 weeks -0.037 / -0.044 (0.03): none of a hot start's gap the model doesn't already credit. The add/drop band (ranks 120-450): +0.067 (0.034) / +0.049 (0.041) next week, +0.058 / +0.046 over 4 weeks, +0.007 / -0.011 over 12: ~5% of the gap still shows short term (Evangelista ~+0.07 a game), nothing for the long run. `SKATER_K` x0.5 / 0.75 / 1 / 1.5: x1 or x1.5 best on MAE in every window (4 weeks all 0.848-0.856, 0.827-0.837), pairwise tied within 0.3 pp; x0.5 worst at 4 and 12 weeks in both seasons. So `SKATER_K` stays. Newcomers (no NHL history; here the position fallback, live DFO): +0.43 (0.11) / +0.02 (0.11), x0.5 the best MAE at 12 weeks in both (0.567 vs 0.587, 0.659 vs 0.675) on 130-240 player-Mondays: a faster update repairs the fallback prior's known bias, which the live DFO prior may not have. Open: test it once the DFO projections are archived |
| Role blend: ice-time half-life 6 games, prior 3 games (`scripts/backtest.py --role-grid`, 2026-10-03) | Half-lives 2-9 x prior 0.5-3, scored on 2024-25 and 2025-26, next week and next 4 weeks: none beats 6 / 3 on MAE and pairwise in both seasons (differences <= 0.003 MAE, 0.2 pp). A separate PP half-life changed nothing. After a role jump (last 3 games 3+ min above the 10 before), every skater (`--all-players`), the model under-projects relative to everyone else by ~0.25-0.3 pts/game next week (2024-25: -0.19 vs +0.13 overall; 2025-26: -0.17 vs +0.07) and ~0.15 over 4 weeks, but faster settings remove that bias only by chasing noise (MAE worse). Half of it in the top-400 pool was selection on the season's outcome. So box-score ice time is too noisy to act on faster; a cleaner signal (DFO line charts, archived since 2026-10-03) is the next test |
| Age curve | Fit on 2024-25, checked on 2025-26: season-level MAE 0.628 -> 0.580, age bias mostly gone. In-season backtest 1.599 -> 1.595 (partly in-sample) |
| Age curve, young side removed (2026-10-03) | The 20+ GP fit saw only young players who stuck. On every skater (`scripts/backtest.py --all-players`) it over-projected under-24s by +0.09 (2024-25) / +0.18 (2025-26) pts/game. A young-side slope of 0 had the best MAE in both seasons, next week and next 4 weeks, on all skaters, the projected top 450 and under-24s (e.g. all, next week: 1.466 -> 1.461, 1.452 -> 1.445), pairwise equal or better; under-24 bias -0.09 / -0.01. Top-400 backtest (outcome-picked, favors young risers) still 1.595 -> 1.593. The old side stays: unaged, 34+ were +0.25 to +0.31 over. `check_sigma` now ages priors like the bot: teams' mean error -0.13 sigma unaged, -0.04 old curve, -0.01 new |
| A goalie's track record barely predicts his points per start | Backtest pairwise 51% (a coin flip), so the game model dominates |
| Per-game variance: skater ~2.5 x xFP, goalie start ~21 | 2025-26 game logs (used by `engine/matchup.py`). They set P(win)'s spread, so also what a point is worth in win odds and the add price (`engine/addprice.py`); `MODEL_SD_SHARE` 0.08 on top is a guess |
| P(win) spread (`scripts/check_sigma.py`, 2026-10-01) | 2025-26, 20 simulated leagues, 3520 matchups projected as the bot does: error / sigma has SD 1.01 per team-week, actual margin spread 42.9 vs model 44.7 pts, calibration within ~3 pts except 80-100% (88% predicted, 83% won). Sigma is right. But a projected margin point shows up as 0.87 in results, and teams score 0.46 sigma below projection (overprojection; it cancels between two teams) |
| Injured / scratched players return slowly, and slower the longer they've been out (`engine/availability.RETURN_CURVES`) | `scripts/fit_absence.py`, regulars (14+ of the team's last 20 games): after missing 1-2 team games, P(plays) 0.32 in 1-2 days, 0.56 in 1-2 weeks, ~0.67 by 4-6 weeks; after 16+, 0.03 / 0.16 / 0.36. Fit on 2024-25; 2025-26 within 0.06 (6-15 missed at 2+ weeks: up to 0.13 higher). Replaces "DFO out = zero for the whole horizon" |
| Return curves in P(win) (`check_sigma`, 2026-10-01) | Projecting absent skaters along the curves (and healthy ones at 0.97, as the bot does) cut the mean error per team-week from -0.36 to -0.13 sigma; SD of the error 0.96, calibration within ~3 pts except 80-100% (88% predicted, 85% won). The old replay's -0.45 was partly traded players projected on their final team's schedule (fixed: -0.36). Brier isn't comparable between the two replays: their lineups, so their results, differ |
| Healthy regulars miss games too: P(plays) 0.96 in 1-2 days, 0.89 at 4-6 weeks (`fit_absence`, all 3 seasons) | The bot uses 0.97 this week and 0.97 x DFO durability in the long run. Not changed yet: open question below |
| A healthy goalie keeps his starts: 98% of them a week on, 95% two weeks on, 90% by 4-6 weeks (`availability.GOALIE_KEEP`) | `scripts/fit_absence.py --goalies`: starts k days on over his share of the last 10, relative to 3-6 days (back-to-backs and the share's drift to the mean are apart). Fit 2024-25; 2023-24 and 2025-26 within 0.04. Used in the long run, all week or nothing, so losing a goalie takes his starts (a third goalie's insurance) |
| Each goalie's own record moves who starts (`availability.OWN_START_ODDS`, `FORM_ODDS`; replaced `LAST_RESULT_ODDS` 2026-10-20) | `scripts/fit_goalie_form.py` (Check: goalie-form): a conditional logit over the team's goalies with a start in its last 10, offset log(blended share): his own last start's result (W, L, L bad) by team games since (1, 2, 3+), and his goals saved above average over his last 5 starts. Fit 2023-25, checked on 2025-26, by team games ahead. Next game: pulled 1 game ago x0.31, 2 ago x0.63, 3+ ago x0.39 (lost the net); lost 1 ago x0.59; won and then sat x1.74 (his turn); form x1.042 a goal; log loss 0.690 (the old rule) -> 0.658 (shares alone 0.715). Games 2-3: 0.701 -> 0.687 (the old rule didn't reach them). 4-7 / 8-15 / 16-30: 0.714 / 0.718 / 0.727 -> 0.711 / 0.716 / 0.725, form x1.02 a goal (each season 1.01-1.03), mostly form. Each season alone within ~0.1 of the pooled odds. Not past 30 games, not on back-to-backs. Kuemper 2026-10-20 (pulled 2 games ago, -5 goals, partner lost the last game): ~60% instead of 70% |
| ~~The last result moves the next start (`availability.LAST_RESULT_ODDS`)~~ Superseded 2026-10-20, kept as the baseline | `scripts/fit_goalie_starts.py`, the last starter's odds of starting the team's next game (not a back-to-back) vs his blended share: after a win x1.01, a loss x0.62, a loss with 5+ GA or pulled x0.32 (fit 2023-25, n=3916); 2025-26 alone 0.96 / 0.63 / 0.35, log loss 0.651 -> 0.625. Two games on it's mixed (W 1.34, L 1.22, L bad 0.74), not modeled. Not fit on back-to-backs (too few) |
| An injured goalie's starts go to his healthy teammates (`availability.ABSENT_TO_TEAMMATES` 0.30, `ABSENT_TO_TEAMMATES_KNOWN` 0.45) | `scripts/fit_goalie_absence.py`, 2026-10-13 (Nico: Garand behind an injured Shesterkin). Before, the absent starter's starts went nowhere: his backup's share rose only as he started. A starter (5+ of the last 10) missing 3 team games in a row, his share times his odds of still being out (return curve) split among the teammates by share: fit 2023-25 0.30 (each season 0.25-0.35); 2025-26 log loss 0.599 -> 0.587, better in every horizon (0-6, 7-13, 14+ days); the backup's predicted starts 38% -> 47%, actual 47%. Absences that lasted 15+ more games (all his share freed, as news with a timeline tells): 0.45 (seasons alone 0.35 / 0.65 / 0.65; 2025-26 log loss 0.811 -> 0.724, the backup 28% -> 44%, actual 48%), so still a little low. Absences of 2 games: 0.25; of 4: 0.45 |
| Back-to-back repeat (`BACK_TO_BACK_REPEAT` 0.15) | Same script: the goalie who started last night starts again at 0.09 / 0.13 / 0.16 of his share (2023-24 / 24-25 / 25-26, n ~350 each, rising); 0.15 = 2024-26 pooled. Was 0.35, a guess |
| Goalie count by value (`scripts/sim_goalies.py`, 2026-10-02) | See the decision log: as good as always-3 (+0.05 +/- 0.10 wins), always-2 clearly worse. Replay assumptions: starters known on the day, an add worth 9 pts over 4 weeks, skaters healthy in projections |
| Opponent and arena effects on skaters: not worth modeling (`scripts/backtest_venue.py`, 2026-10-03) | Per-stat factors (shots, hits, blocks, goals, assists) for the game's arena (scorer bias) and opponent, shrunk, known as of each Monday, relative to the arenas and opponents a projection already holds. MAE minus plain, 2025-26 / 2024-25: arena +0.003 (+/- 0.001) / -0.000 (+/- 0.001), opponent +0.002 (+/- 0.002) / -0.002 (+/- 0.001), both +0.006 (+/- 0.002) / -0.001 (+/- 0.002); pairwise unchanged (63.8%, 62.9-63.0%). Adjustments are small (RMS 0.24-0.28 pts a game) and don't beat noise in both seasons |
| Team margins realize below their projected size, more so further ahead (`scripts/check_sigma.py --ahead`, `--season`, 2026-10-09) | Projected on the week's Monday / a week before / two weeks before: 0.77 / 0.76 / 0.67 (2024-25), 0.84 / 0.74 / 0.73 (2025-26); the spread of results around the projection right (x0.92-1.03). In P(win) since 2026-10-09 at the averages, 0.80 / 0.75 / 0.70 (`matchup.MARGIN_REALIZES`, `MARGIN_REALIZES_AHEAD`) |
| Gaps between fringe skaters (projected-xFP ranks 120-450: the adds and drops) do show up (`scripts/check_gaps.py`, 2026-10-09) | Within-Monday slope of actual on projected points, 2024-25 / 2025-26 (+/- 0.02-0.05): this week 1.02 / 1.02, next week 0.95 / 0.96, the week after 0.91 / 0.87, weeks 3-6 0.86 / 0.81, weeks 7-12 0.82 / 0.70, 13-20 0.76 / 0.72. So a move's gain isn't overstated this week, and a long-run edge mostly holds (the long run's 0.5 discount is below it). Weeks ahead counted at 0.95 / 0.89 (`matchup.GAP_REALIZES`) |
| Our model vs Yahoo | 711-skater preseason export: Spearman 0.95. Free-agent D after the age fix: veterans within ~0.1-0.3 pts/game |
| `PROJECTION_WEIGHT` 0.5 holds; the optimum is 0.25-0.5 (`scripts/check_preseason.py`, 2026-12-09, a review) | DFO's Sept 23 2026 preseason set (archived 2026-12-09, data repo `dfo_projections/`) on 2026-27 to Dec 9, skaters with history and a DFO row, differences vs 0.5 (SE, clustered by player). Season so far, 10+ GP (540): weight 1 MAE +0.023 (0.008), 0.75 +0.009 (0.004), 0.25 +0.001 (0.004), 0 +0.012 (0.0075). In season as the bot projects, next week (5,033 rows): 1 +0.0077 (0.0021), 0.75 +0.0031 (0.0010), 0.25 -0.0017 (0.0010); the band (ranks 120-450) 0.25 -0.0030 (0.0012), not over 4 weeks (-0.0016, 0.0024) or on pairwise. More DFO weight is worse by 2.5-3.7 SE everywhere; 0.25 and 0.5 tie. One season: re-run in February and at season end. Newcomers: n 6, untestable (all signs as the live rule) |
| DFO durability ranks players right, but its level is ~0.07 high (`check_preseason`, 2026-12-09) | Every DFO row with a team (582), share of team games played so far against min(GP/82, 0.97): slope 0.82 (0.16), played - expected -0.071 (0.010), in every bin from 0.80 up (0.95-1.00: expected 0.965, played 0.887). The level matches the healthy decay (0.96 -> 0.89) below; it mostly cancels in a swap (durability counts only on the edge over replacement). Includes current injuries and AHL time; a full-season number against 27 team games |
| A league environment factor per stat: no gain (`scripts/backtest.py --environment`, 2026-12-09) | Every prior's rate x pooled this-season actual / expected, shrunk toward 1 (grids in events and skater-games, raw, last season's carried): 2025-26 MAE +0.0003 to +0.0035 a game (2-9 SE worse), pairwise within 0.06pp; picked on one season it loses on the other both ways. 2026-27 is the strongest environment of four (points 1.047 vs history priors; PP points and hits the highest), but mostly a level; the scorer-vs-grinder gap it would move is ~0.01 a game. Hits and blocks start every season high (seasonal, not an environment) |
| Goals from shots x a regressed shooting %: not enough (`scripts/backtest.py --shooting`, 2026-12-09) | Goals = projected SOG x SH% (career + this season, 150 pseudo-shots, fit both ways): goals' squared error -0.4% (2+ SE every skater, next week), fantasy-point MAE -0.001 to -0.003 a game (2 SE both seasons only on the outcome-picked top 400 next week), pairwise within 0.1pp; the band at 4 weeks 2024-25 pairwise -0.12pp (0.04), worse. After a role jump mixed (-0.249 -> -0.264 bias 2024-25), so it doesn't fix that under-projection. Live goals update stays |
| The margin shrink comes from games, mostly goalie starts, not rates (`scripts/check_sigma.py --decompose`, 2026-12-09) | 16 leagues each, slope this week / +1 / +2: as now 0.78 / 0.77 / 0.69 (2024-25), 0.88 / 0.83 / 0.71 (2025-26); with each player's actual games and starts (rates projected) 0.95 / 0.94 / 0.93 and 1.02 / 1.01 / 0.98. Goalie part 0.54-0.73 as projected, 0.89-0.92 with the week's start shares known; skater part 0.86-1.01. Healthy availability by horizon (0.96 -> 0.88) +0.01 / +0.03 / +0.05; a streamer in projection and outcome -0.06 to +0.04. A bot-like projection against a realistic outcome (nightly lineup, third-goalie fill-in) reproduces 0.80 / 0.75 / 0.70, so `MARGIN_REALIZES` stays. Live, 112 logged team-weeks: 0.62 (0.16), weeks 7-10 0.75 (0.18). Sigma stays right (x0.91-1.04). Levers left: availability by horizon, weekly goalie start shares |

## Judgment calls (untested, labeled in code)
- `PROJECTION_WEIGHT = 0.5`: checked on one season since the preseason set was archived (2026-12-09,
  evidence table): the optimum is 0.25-0.5. Re-run `check_preseason` in February and at season end.
- The DFO half isn't age-adjusted (the curve was fit on history only).
- A newcomer's PP rate starts at the position's average (`with_projection(implied_pp=True)`): a fix of
  units (2026-10-14), not fit. Check in-season: newcomers' PP points per 60 PP minutes vs veterans'.
- Durability = DFO projected GP / (82 x 0.97). It is only used for long-run value, and since
  2026-10-09 only on a player's edge over a replacement-level free agent (`matchup.durability`). Its ranking
  checks out, its level runs ~0.07 high (`check_preseason`, 2026-12-09).

## Known weaknesses / open questions
- Players with no NHL history get the position fallback prior, which over-projects them by
  +0.05 to +0.33 pts/game (2026-10-03, every skater). The bot gives most of them DFO's projection
  whole, so it matters only for call-ups DFO doesn't project. Unfixed.
- Team margins realize at ~0.80 (more below further ahead) while fringe players' gaps realize in
  full this week (`check_gaps` 1.02): the overstatement is in whole teams (stars, depth), not in the
  add/drop band. P(win) now reads margins at their realized size. Where it comes from (2026-12-09,
  `check_sigma --decompose`): games, mostly goalie start shares; with actual games and starts it's 0.93-1.02.
- Injury news timelines (`availability.news_back`, from DFO's latest news, `clients/injury_news.py`):
  "out for the season" means 0. A stated date still ahead (fresh): 0.13 in the 7-4 days before it,
  0.32 in the 3 before (0.38 played, capped so the odds never fall on the stated day), then a 1-2 game absence's return curve; a date already past while he's
  still listed (stale): a 3-5 game absence's curve from it. Fit 2026-12-06 (`scripts/check_news_return.py`,
  DFO archive news 2026-10-13 to 12-05, 55 fresh stated dates): from the stated day players played 0.61
  (0.08) of team games (the rule before, 0 then the 3-5 game curve, said 0.42), 0.24 (0.07) in the 6 days
  before it (said 0); Brier from a week before 0.256 -> 0.214 (0.020). In sample, one season, 2 goalies
  among the 55: re-run monthly. Stale news (5 players) stays out longer than either curve says.
- Return curves are fit on skaters; injured goalies use them too (times their start share).
  Day-to-day / game-time decisions (0.6 tonight, 0.85 tomorrow, then healthy) are a judgment
  call: DFO statuses aren't archived.
- Healthy skaters' availability falls from 0.96 to 0.89 over six weeks (`fit_absence`); the
  long run's 0.97 x durability may double count or miss part of that. Check before changing.
- Relief goalie appearances are ignored (they can't be planned).
- Yahoo projects fewer games than DFO for injury-prone players (Letang 61 vs 77).
  Yahoo exports aren't in the repo (public), so they can't be used in CI.
- Goalie start share early in the season rests on DFO's projected GS until real starts accumulate.

## Changing the model
Add a variant to `scripts/backtest.py`, compare MAE **and** pairwise on the same
player-weeks, and fit any new curve on one season before checking it on the next.
Record the result in the evidence table above.
