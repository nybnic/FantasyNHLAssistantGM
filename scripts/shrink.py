"""Shrinking a move's value for the optimizer's curse, for the replay's variants only
(scripts/replay.py "tenure daily factors" / "eb" / "goalie half"; review finding 2, 2026-12-09).

The plan makes the best of many noisy move values, so the values it acts on run high, and
unevenly by part (this week, the weeks ahead, later) and by kind (a goalie in it or not). The
pacing price absorbs a uniform shrink, so only one that differs by part, kind or noise can
change which moves are made. Three ways, each scaling a move's gain points by part before its
value (P(win) this week, the weeks ahead, later points) is read:
- factors: each part's realization slope by move kind, fit on one seed's audit (`fit_factors`)
  and applied on another's;
- eb: James-Stein style, each move's gain x S^2 / (S^2 + N^2): N^2 the noise of its rate a week
  from the players' games of evidence and a goalie's start share (from his team's last 10
  starts), S^2 the spread of the plausible candidates' rates that day less their mean noise;
- goalie half: a crude control, later points of any move with a goalie in it x 0.5.
Nothing here changes the live engine (the engine freeze): these are replay variants.
"""
from __future__ import annotations

import datetime as dt
from statistics import mean

from engine import matchup

COMPONENTS = ("now", "ahead1", "ahead2", "later")
MOVE_KINDS = ("skater, same position", "skater, position change", "goalie for goalie",
              "goalie for skater", "skater for goalie")
GOALIE_KINDS = {"goalie for goalie", "goalie for skater", "skater for goalie"}
MIN_KIND_MOVES = 100  # fewer moves of a kind: its parts take the all-moves factor (judgment call)
FACTOR_RANGE = (0.0, 1.5)  # a fit factor is clipped to this (judgment call)
# The noise model behind "eb" (judgment calls, labeled; only their relative sizes matter much):
SKATER_PRIOR_GAMES = 40  # a skater's prior, in games of evidence (SKATER_K runs 10-200 by stat, ~40 by points)
GOALIE_SHARE_STARTS = 10  # the replay's start share: his team's last 10 starts
GOALIE_PRIOR_STARTS = 20  # a goalie's per-start prior, in starts (GOALIE_K 15-60 by stat)
SIGNAL_FLOOR = 0.25  # S^2 at least this share of the candidates' mean square rate
GOALIE_HALF = 0.5  # "goalie half": a goalie move's later points x this


def move_kind(add_goalie: bool, drop_goalie: bool, add_pos: str | None = None, drop_pos: str | None = None) -> str:
    """The move's kind (MOVE_KINDS): a goalie in it, else whether the skaters share a position."""
    if add_goalie:
        return "goalie for goalie" if drop_goalie else "goalie for skater"
    if drop_goalie:
        return "skater for goalie"
    return "skater, same position" if add_pos == drop_pos else "skater, position change"


def slope(pred: list[float], real: list[float]) -> float:
    """Realized on predicted through the origin (least squares): how much of a predicted point shows up,
    weighted to the big predictions (the ones the plan acts on)."""
    den = sum(p * p for p in pred)
    return sum(p * r for p, r in zip(pred, real)) / den if den else 1.0


def parts_of(record: dict) -> dict[str, tuple[float, float]]:
    """An audit record's parts (replay.realized): component -> (predicted points, realized points)."""
    real, ahead = record["real"] + [0.0] * 3, record["ahead_pts"] + [0.0, 0.0]
    return {"now": (record["week_pts"], real[0]), "ahead1": (ahead[0], real[1]),
            "ahead2": (ahead[1], real[2]), "later": (record["later_pts"], sum(record["real"][3:]))}


def fit_factors(records: list[dict]) -> dict[str, dict[str, float]]:
    """Each part's realization slope, by move kind ("all": every move), clipped to FACTOR_RANGE;
    a kind with under MIN_KIND_MOVES moves takes the all-moves factors."""
    clip = lambda f: min(max(f, FACTOR_RANGE[0]), FACTOR_RANGE[1])

    def fit(rs):
        parts = [parts_of(r) for r in rs]
        return {c: clip(slope([p[c][0] for p in parts], [p[c][1] for p in parts])) for c in COMPONENTS}

    table = {"all": fit(records)}
    for kind in MOVE_KINDS:
        rs = [r for r in records if r.get("move_kind") == kind]
        table[kind] = fit(rs) if len(rs) >= MIN_KIND_MOVES else dict(table["all"])
    return table


def factors_for(table: dict, kind: str) -> tuple[float, float, float, float]:
    """(now, week +1, week +2, later) factors for a move of `kind`."""
    row = table.get(kind) or table["all"]
    return tuple(row[c] for c in COMPONENTS)


def goalie_half(kind: str) -> tuple[float, float, float, float]:
    return (1.0, 1.0, 1.0, GOALIE_HALF if kind in GOALIE_KINDS else 1.0)


def scale_gain(gain: dict[dt.date, float], ahead_days: list, f: tuple[float, float, float, float]
               ) -> dict[dt.date, float]:
    """The gain after this week with the weeks ahead at f[1], f[2] and the days after them at f[3]."""
    near = [set(days) for days in ahead_days]
    out = {}
    for d, g in gain.items():
        k = next((i for i, days in enumerate(near) if d in days), None)
        out[d] = g * (f[1 + k] if k is not None and k < 2 else f[3])
    return out


def skater_rate_var(xfp: float, games: int) -> float:
    """The noise of a skater's points a game, from his games of evidence (a game's variance
    SKATER_VARIANCE_PER_XFP x xfp, over this season's games and the prior's)."""
    return matchup.SKATER_VARIANCE_PER_XFP * max(xfp, 0.0) / (games + SKATER_PRIOR_GAMES)


def goalie_rate_var(share: float, gx: float, starts: int) -> float:
    """The noise of a goalie's points a team game (share x points a start): the share from
    GOALIE_SHARE_STARTS starts (a Beta posterior on a flat prior) and his points a start."""
    n = GOALIE_SHARE_STARTS
    k = share * n
    share_var = (k + 1) * (n - k + 1) / ((n + 2) ** 2 * (n + 3))
    return gx * gx * share_var + share * share * matchup.GOALIE_START_VARIANCE / (starts + GOALIE_PRIOR_STARTS)


def move_noise(add_var: float, add_games_wk: float, drop_var: float, drop_games_wk: float) -> float:
    """The noise of a move's gain a week: the add's and the drop's rate noise over their games a week."""
    return add_games_wk ** 2 * add_var + drop_games_wk ** 2 * drop_var


def signal_var(rates: list[float], noises: list[float]) -> float:
    """S^2 for a James-Stein shrink toward 0: the candidates' mean square rate less their mean
    noise (the method of moments), at least SIGNAL_FLOOR of the mean square."""
    if not rates:
        return 0.0
    m2 = mean(r * r for r in rates)
    return max(m2 - mean(noises), SIGNAL_FLOOR * m2)


def eb_factor(signal: float, noise: float) -> float:
    """The share of a move's estimated gain kept: S^2 / (S^2 + N^2)."""
    return signal / (signal + noise) if signal + noise > 0 else 1.0
