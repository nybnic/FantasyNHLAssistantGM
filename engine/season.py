"""The season: playoff and title odds, and how much this week's matchup
matters next to a typical one.

H2H decides the title in three playoff weeks (8 of 16 teams, reseeded each
round, a tied week to the higher seed), reached by the regular season's wins
(ties in the standings broken by points for: Yahoo's usual rule, not yet
confirmed for this league). So a week's win is worth what it does to the
title odds, and that varies: a bubble team's late weeks matter more than a
locked-in team's.

`simulate` plays out the rest of the season many times:
- each team scores a normal week around its projected weekly mean
  (`team_strengths`: the best lineup over a typical week), with its spread;
- every team plays its real opponents (config.league.SCHEDULE and league_pairs,
  the whole league's schedule, since 2027-01-02; the other 14 teams were paired
  at random before);
- this week's result is mine with the plan's P(win);
- standings start from the latest recorded ones (`state["standings"]`), else
  even, and rank by wins then points for;
- the top 8 play reseeded rounds: 1 v 8, 2 v 7, ...

A week's leverage is P(playoffs | win it) - P(playoffs | lose it): what a
regular-season win buys, mostly. Measured on the title instead, it drowned in
the simulated brackets' noise (the same setup read 0.76x to 1.12x a typical
week across seeds); what it leaves out is seeding, which only changes who you
meet. Untested: there is no standings history to backtest it on, and the
numbers are only as good as the team projections, which run a little high
(model/CLAUDE.md). Known bias: this week's result is forced without its
points, so its leverage leaves out the points-for tiebreak and reads ~10% low
next to later weeks' (even teams: 0.91x where 1x is due).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from config.league import LEAGUE_TEAMS, PLAYOFF_TEAMS, PLAYOFF_WEEKS, PRIZE_SHARES, REGULAR_SEASON_WEEKS, SCHEDULE, \
    league_pairs

SIMS = 10000


@dataclass
class SeasonOdds:
    playoffs: float  # P(make the playoffs)
    title: float  # P(win the title)
    leverage: float  # this week: P(playoffs | win it) - P(playoffs | lose it)
    typical: float  # the average leverage of the regular-season weeks left after this one
    seed: float  # expected seed when making the playoffs
    by_week: dict[int, float] = field(default_factory=dict)  # regular-season week -> leverage
    # The prize pool (config.league.PRIZE_SHARES): P(1st after the regular season), P(runner-up),
    # P(third: the semifinal losers' game in the last week), and the expected share of the pool.
    regular_season: float = 0.0
    runner_up: float = 0.0
    third: float = 0.0
    prize: float = 0.0
    prize_leverage: float = 0.0  # this week: the pool's expected share if won - if lost

    @property
    def weight(self) -> float:
        """This week's win next to a typical remaining week's (1 = typical)."""
        return self.leverage / self.typical if self.typical > 0 else 1.0


def simulate(strengths: dict[str, tuple[float, float]], me: str, week: int, p_win: float,
             standings: dict[str, dict] | None = None, sims: int = SIMS, seed: int = 7,
             schedule: tuple[str, ...] = SCHEDULE, pairs: list | None = None) -> SeasonOdds | None:
    """`strengths`: team -> (mean, sd) of its weekly points, every team
    including `me`. `week`: this week, still being played (its result is mine
    with `p_win`). `standings`: team -> {"w", "pf"} before this week. `pairs`:
    this week's other matchups (All Matchups screenshots), played instead of
    the league schedule's when they cover every other team. None outside the regular
    season, or without every team's strength.
    This week's leverage compares the same simulated seasons with the week
    won and lost (paired: they differ only where the result flips a playoff
    spot); a later week's, seasons that won it against seasons that lost it."""
    setup = _setup(strengths, me, week, schedule, pairs)
    if setup is None:
        return None
    names, weeks_left, fixed = setup

    def run(p: float):
        return _season(names, strengths, standings or {}, weeks_left, schedule, p, sims, seed, fixed)

    made, title, my_seed, my_won, _, place = run(p_win)
    by_week = {}
    for k, w in enumerate(weeks_left[1:], 1):
        won = my_won[:, k]
        if won.any() and (~won).any():
            by_week[w] = float(made[won].mean() - made[~won].mean())
    if_won, if_lost = run(1.0), run(0.0)
    leverage = float(if_won[0].mean() - if_lost[0].mean())
    first = my_seed == 1
    return SeasonOdds(
        playoffs=float(made.mean()), title=float(title.mean()), leverage=leverage,
        typical=float(np.mean(list(by_week.values()))) if by_week else leverage,
        seed=float(my_seed[made].mean()) if made.any() else 0.0, by_week={week: leverage, **by_week},
        regular_season=float((first & made).mean()), runner_up=float((place == 2).mean()),
        third=float((place == 3).mean()), prize=float(prize_share(first & made, place).mean()),
        prize_leverage=float(prize_share((if_won[2] == 1) & if_won[0], if_won[5]).mean()
                             - prize_share((if_lost[2] == 1) & if_lost[0], if_lost[5]).mean()),
    )


def prize_share(first: np.ndarray, place: np.ndarray) -> np.ndarray:
    """My share of the pool in each simulated season: 1st after the regular season, and
    the playoffs' top three (config.league.PRIZE_SHARES)."""
    return (PRIZE_SHARES["regular_season"] * first + PRIZE_SHARES["champion"] * (place == 1)
            + PRIZE_SHARES["runner_up"] * (place == 2) + PRIZE_SHARES["third"] * (place == 3))


def _setup(strengths, me, week, schedule, pairs):
    """(team names, me first; the weeks left; each week's other pairings as team
    indexes: this week's `pairs` when they cover every other team, else the league's
    schedule, else none known), or None outside the regular season or without every
    team's strength."""
    weeks_left = list(range(week, REGULAR_SEASON_WEEKS + 1))
    if (not 1 <= week <= REGULAR_SEASON_WEEKS or len(strengths) < LEAGUE_TEAMS or me not in strengths
            or any(schedule[w - 1] not in strengths for w in weeks_left)):
        return None
    names = [me] + sorted(t for t in strengths if t != me)
    index = {t: i for i, t in enumerate(names)}
    fixed = {}
    for w in weeks_left:
        mine = {index[schedule[w - 1]], 0}
        for source in ((pairs or []) if w == week else [], league_pairs(w)):
            known = [(index[a], index[b]) for a, b in source if a in index and b in index
                     and not {index[a], index[b]} & mine]
            covered = {i for pair in known for i in pair}
            if len(covered) == len(names) - 2 and len(known) * 2 == len(covered):
                fixed[w] = known
                break
    return names, weeks_left, fixed


def _season(names, strengths, standings, weeks_left, schedule, p_win, sims, seed, fixed=None,
            boost: tuple[float, tuple[float, ...]] | None = None, out: dict | None = None):
    """(made the playoffs, won the title, my seed (0 out), my result in each week left, whom I
    faced each playoff round, my place: 1-3, 4 out in the semifinal and third-place game,
    0 otherwise) per simulated season. The same seed gives the same seasons whatever
    `p_win`. `fixed`: week -> its other pairings (team indexes); a week without is paired
    at random. `boost`: (points a week added to my mean in the regular weeks after this one, and in each playoff week), for a
    trade's worth: the draws are the same, so the seasons are paired. `out`, when given, gets every
    team's final wins and points for, the final order (team indexes, 1st first) and the champion
    (`standings_table`): extra outputs that leave the draws as they are."""
    rng = np.random.default_rng(seed)
    index = {t: i for i, t in enumerate(names)}
    mean = np.array([strengths[t][0] for t in names])
    sd = np.array([strengths[t][1] for t in names])
    wins = np.tile(np.array([float(standings.get(t, {}).get("w", 0)) for t in names]), (sims, 1))
    pf = np.tile(np.array([float(standings.get(t, {}).get("pf", 0.0)) for t in names]), (sims, 1))
    my_won = np.zeros((sims, len(weeks_left)), dtype=bool)
    rows = np.arange(sims)
    regular, playoff = boost or (0.0, (0.0,) * len(PLAYOFF_WEEKS))
    for k, w in enumerate(weeks_left):
        score = rng.normal(mean, sd, size=(sims, len(names)))
        if k:
            score[:, 0] += regular
        pf += score
        opponent = index[schedule[w - 1]]
        others = np.array([i for i in range(1, len(names)) if i != opponent])
        order = others[rng.random((sims, len(others))).argsort(axis=1)]
        if fixed and w in fixed:  # the random order is drawn all the same: the later draws don't move
            order = np.tile(np.array([i for pair in fixed[w] for i in pair]), (sims, 1))
        for a, b in zip(order[:, 0::2].T, order[:, 1::2].T):
            a_won = score[rows, a] > score[rows, b]
            wins[rows, a] += a_won
            wins[rows, b] += ~a_won
        draw = rng.random(sims)
        won = draw < p_win if k == 0 else score[:, 0] > score[:, opponent]
        my_won[:, k] = won
        wins[:, 0] += won
        wins[:, opponent] += ~won
    seeds = np.lexsort((-pf, -wins))[:, :PLAYOFF_TEAMS]  # by wins, then points for
    made = (seeds == 0).any(axis=1)
    title, faced, place = _playoffs(seeds, mean, sd, rng, playoff, out)
    if out is not None:
        out.update(wins=wins, pf=pf, order=np.lexsort((-pf, -wins)))
    return made, title, np.where(made, (seeds == 0).argmax(axis=1) + 1, 0), my_won, faced, place


def _playoffs(seeds: np.ndarray, mean: np.ndarray, sd: np.ndarray, rng: np.random.Generator,
              boost: tuple[float, ...] = (0.0, 0.0, 0.0), out: dict | None = None
              ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Whether team 0 (me) wins the title in each simulated bracket (`seeds`:
    team indexes, best seed first), whom I face each round (sims x rounds,
    -1 where I'm not playing), and my place (1-3; 4 after losing the semifinal and
    the third-place game; 0 out earlier or not in). Reseeded: each round the best
    remaining seed plays the worst; a tie goes to the higher seed. The semifinal's
    losers play for third in the final's week (config.league.PRIZE_SHARES; drawn
    after the final, so the title odds are as before). `boost`: points added to my mean each round."""
    alive = seeds.copy()  # stays in seed order: the higher seed is always on the left
    faced = np.full((len(seeds), len(PLAYOFF_WEEKS)), -1)
    semi_losers = None
    base = mean
    for r, _ in enumerate(PLAYOFF_WEEKS):
        mean = base.copy()
        mean[0] += boost[r]
        half = alive.shape[1] // 2
        high, low = alive[:, :half], alive[:, ::-1][:, :half]
        faced[:, r] = np.maximum(np.where(high == 0, low, -1).max(axis=1), np.where(low == 0, high, -1).max(axis=1))
        high_won = rng.normal(mean[high], sd[high]) >= rng.normal(mean[low], sd[low])
        winners = np.where(high_won, high, low)
        losers = np.where(high_won, low, high)
        if r == len(PLAYOFF_WEEKS) - 2:
            semi_losers = _in_seed_order(seeds, losers)
        alive = _in_seed_order(seeds, winners)
    place = np.where(alive[:, 0] == 0, 1, np.where((losers == 0).any(axis=1), 2, 0))
    if semi_losers is not None and semi_losers.shape[1] == 2:
        high, low = semi_losers[:, 0], semi_losers[:, 1]
        third = np.where(rng.normal(mean[high], sd[high]) >= rng.normal(mean[low], sd[low]), high, low)
        in_game = (semi_losers == 0).any(axis=1)
        place = np.where(in_game, np.where(third == 0, 3, 4), place)
    if out is not None:
        out["champion"] = alive[:, 0]
    return alive[:, 0] == 0, faced, place


def standings_table(strengths: dict[str, tuple[float, float]], me: str, week: int, p_win: float,
                    standings: dict[str, dict] | None = None, sims: int = SIMS, seed: int = 7,
                    schedule: tuple[str, ...] = SCHEDULE, pairs: list | None = None) -> list[dict] | None:
    """The final regular-season standings as the simulated seasons see them, from the same
    seasons as `simulate` (same inputs and seed, so my row's playoff odds are the headline's):
    each team's record now, its expected final wins (and the 10th-90th percentile), expected
    points for, average final place, P(playoffs), P(1st after the regular season) and
    P(title), best expected place first. Ties so far stay ties: the weeks left have none.
    None where `simulate` gives none."""
    setup = _setup(strengths, me, week, schedule, pairs)
    if setup is None:
        return None
    names, weeks_left, fixed = setup
    standings = standings or {}
    out: dict = {}
    _season(names, strengths, standings, weeks_left, schedule, p_win, sims, seed, fixed, out=out)
    wins, pf, order, champion = out["wins"], out["pf"], out["order"], out["champion"]
    place = np.empty_like(order)
    np.put_along_axis(place, order, np.arange(1, len(names) + 1)[None, :].repeat(len(order), 0), axis=1)
    rows = []
    for i, team in enumerate(names):
        now = standings.get(team, {})
        lo, hi = np.percentile(wins[:, i], [10, 90])
        ties = int(now.get("t", 0) or 0)
        rows.append({"team": team, "w": int(now.get("w", 0) or 0), "l": int(now.get("l", 0) or 0), "t": ties,
                     "pf": float(now.get("pf", 0.0) or 0.0), "mean": float(strengths[team][0]),
                     "wins": float(wins[:, i].mean()), "losses": float(REGULAR_SEASON_WEEKS - ties - wins[:, i].mean()),
                     "wins_lo": float(lo), "wins_hi": float(hi), "final_pf": float(pf[:, i].mean()),
                     "place": float(place[:, i].mean()), "playoffs": float((place[:, i] <= PLAYOFF_TEAMS).mean()),
                     "first": float((place[:, i] == 1).mean()), "title": float((champion == i).mean())})
    return sorted(rows, key=lambda r: r["place"])


def prize_change(strengths: dict[str, tuple[float, float]], me: str, week: int, p_win: float,
                 regular: float, playoff: tuple[float, ...], standings: dict[str, dict] | None = None,
                 sims: int = SIMS, seed: int = 7, schedule: tuple[str, ...] = SCHEDULE,
                 pairs: list | None = None) -> dict | None:
    """What a change to my team is worth: `regular` points a week more in the regular weeks after
    this one, `playoff` more in each playoff week (a trade's two sides), as the change in my
    expected share of the prize pool, P(playoffs) and P(title), on the same simulated seasons."""
    setup = _setup(strengths, me, week, schedule, pairs)
    if setup is None:
        return None
    names, weeks_left, fixed = setup

    def run(boost):
        made, title, seed_, _, _, place = _season(names, strengths, standings or {}, weeks_left, schedule, p_win,
                                                  sims, seed, fixed, boost)
        return made, title, prize_share((seed_ == 1) & made, place)

    zero = (0.0, (0.0,) * len(PLAYOFF_WEEKS))
    (m0, t0, p0), (m1, t1, p1) = run(zero), run((regular, tuple(playoff)))
    return {"prize": float(p1.mean() - p0.mean()), "playoffs": float(m1.mean() - m0.mean()),
            "title": float(t1.mean() - t0.mean())}


def playoff_opponents(strengths: dict[str, tuple[float, float]], me: str, week: int, p_win: float,
                      standings: dict[str, dict] | None = None, sims: int = SIMS, seed: int = 7,
                      schedule: tuple[str, ...] = SCHEDULE, pairs: list | None = None) -> dict | None:
    """Whom I'd meet in each playoff week, from the same simulated seasons as
    `simulate`: playoff week -> {"playing": P(I play that round), "opponents":
    {team: P(he's my opponent | I play that round)}}. Who reaches a round and
    who wins it is drawn from the teams' typical weeks (`strengths`), like the
    title odds. None where `simulate` gives none."""
    setup = _setup(strengths, me, week, schedule, pairs)
    if setup is None:
        return None
    names, weeks_left, fixed = setup
    *_, faced, _ = _season(names, strengths, standings or {}, weeks_left, schedule, p_win, sims, seed, fixed)
    out = {}
    for r, w in enumerate(PLAYOFF_WEEKS):
        playing = faced[:, r] >= 0
        counts = np.bincount(faced[playing, r], minlength=len(names)) if playing.any() else np.zeros(len(names))
        out[w] = {"playing": float(playing.mean()),
                  "opponents": {names[i]: float(c / playing.sum()) for i, c in enumerate(counts) if c}}
    return out


def _in_seed_order(seeds: np.ndarray, winners: np.ndarray) -> np.ndarray:
    """`winners` (team indexes per row) reordered by their seed in `seeds`."""
    rank = np.argmax(seeds[:, :, None] == winners[:, None, :], axis=1)  # each winner's seed position
    return np.take_along_axis(winners, np.argsort(rank, axis=1), axis=1)


# Below this, a win barely moves the playoff odds (locked in, or out): said
# so instead of a ratio of two near-zero numbers (wording only).
MIN_LEVERAGE = 0.01


def text(odds: SeasonOdds) -> str:
    """One line for the weekly plan."""
    head = f"Season: playoffs {odds.playoffs:.0%}" + (f" (seed ~{odds.seed:.0f})" if odds.playoffs >= 0.05 else "")
    head += f", title {odds.title:.0%}."
    if odds.leverage < MIN_LEVERAGE:
        return head + " This week's result barely moves your playoff odds."
    weight = odds.weight
    how = ("about like a typical week left" if 0.8 <= weight <= 1.25
           else f"{weight:.1f}x a typical week left")
    return head + f" A win this week: playoffs +{100 * odds.leverage:.0f} pts, {how}."


def weekly_scores(league_weeks: dict, results: dict, me: str) -> dict[int, dict[str, float]]:
    """Week -> team -> its score, for the finished weeks whose every score is known: the
    difference of two Standings screenshots' points for (`league_weeks[w]["points_for"]`,
    cumulative through week w), and week 1's own. Weeks a screenshot skipped (only their
    sum is known) are left out. My score is Yahoo's final where the results have it."""
    cum = {int(w): v["points_for"] for w, v in league_weeks.items() if v.get("points_for")}
    out = {}
    for w in sorted(cum):
        before = cum.get(w - 1) if w > 1 else {}
        if before is None or (w > 1 and set(before) != set(cum[w])):
            continue
        week = {t: round(cum[w][t] - before.get(t, 0.0), 2) for t in cum[w]}
        final = (results.get(str(w)) or {}).get("final") or {}
        if final.get("score") and me in week:
            week[me] = float(final["score"][0])
        out[w] = week
    return out


def all_play(scores: dict[int, dict[str, float]], me: str, results: dict) -> dict | None:
    """Every team's record had it played all 15 others each week (`scores`, weekly_scores),
    and mine in those weeks as it went (`results[w]["final"]["score"]`: mine, theirs): the
    all-play share is a team's strength with the schedule's luck taken out. My expected wins
    = the all-play share x those weeks; luck = actual - expected. None without a week."""
    if not scores:
        return None
    teams = sorted({t for week in scores.values() for t in week})
    rec = {t: [0.0, 0] for t in teams}
    for week in scores.values():
        for t, s in week.items():
            others = [o for o in week.values()]
            rec[t][0] += sum(1.0 if s > o else 0.5 if s == o else 0.0 for o in others) - 0.5  # himself: a tie
            rec[t][1] += len(others) - 1
    table = sorted(({"team": t, "wins": round(w, 1), "games": n, "share": round(w / n, 3) if n else None}
                    for t, (w, n) in rec.items()), key=lambda r: -(r["share"] or 0))
    actual = []
    for w in scores:
        final = (results.get(str(w)) or {}).get("final") or {}
        if final.get("score"):
            mine, theirs = final["score"]
            actual.append(1.0 if mine > theirs else 0.5 if mine == theirs else 0.0)
    mine_row = next((r for r in table if r["team"] == me), None)
    if mine_row is None:
        return {"weeks": sorted(scores), "table": table}
    expected = (mine_row["share"] or 0) * len(scores)
    return {"weeks": sorted(scores), "table": table, "rank": table.index(mine_row) + 1,
            "share": mine_row["share"], "expected_wins": round(expected, 2),
            "actual_wins": sum(actual) if len(actual) == len(scores) else None,
            "luck": round(sum(actual) - expected, 2) if len(actual) == len(scores) else None}
