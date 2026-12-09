"""How fast do the free agents the plan wants get claimed by another team?

The plan makes Nico wait on purpose: a keeper that does nothing this week waits for
Monday (decision log 2026-10-01, 2026-10-03), a goalie add worth it only if he starts
waits for his team's confirmation (2026-10-20), and a move goes in on its exact day.
Each entry says "waiting risks a claim ... untested". This measures that risk.

Data, all committed and offline:
- The league's moves: `transactions_seen` (every add, drop and trade Nico's
  Transactions screenshots showed, at the minute shown, Helsinki time; names as the
  app shows them, "astolarz"). Matched to NHL ids by name, a name shared by two
  players settled by who owned whom in the weekly log.
- Who was a free agent, any minute: the moves played forward from the weekly log's
  owners (`state/xfp_log.csv`, each Monday: every player's owner and our values).
- Our values at the time: the same log's `week_xfp` (the week's expected points, games
  and durability in; `--by rate`: points a game x durability). Ranks are among the free
  agents at the start of each NHL day, skaters and goalies apart, with the latest
  Monday's values (the bot's per-run free-agent values are not logged; the Monday log
  is the nearest record of what it thought then). Week 1's log has no week_xfp, so the
  default window starts with week 2 (2026-10-05), and a suggestion from week 1 is
  ranked with week 2's values (a few days' hindsight).
- The breakout watch's signals (`gm_state.watch.alerted`: player, kind, the last day
  flagged) and the plan's own suggestions (`decisions`, `pending`, `move_forecasts`,
  the current plan and Board): the first time each add was proposed.

Out:
1. The daily hazard (claims by the other 15 teams per free-agent day) by rank bucket,
   with exact Poisson 95% intervals, and P(claimed within 1 / 2 / 3 / 7 days) at that
   hazard (constant, so an average over the bucket's players); by position; by weekday,
   and what waiting for Monday's plan costs from each day at those weekday hazards.
2. When in the day and week claims happen (Helsinki hours; weekdays), and the share of
   a day's claims between the morning plan and the evening's confirmed starters.
3. Breakout-watch signals: of the flagged free agents, how many were claimed within
   1 / 2 / 3 / 7 days of the flag.
4. The plan's suggestions: each add from when it was first proposed, claimed by
   another team (and after how many hours), added by Nico (censored), or still free;
   Kaplan-Meier P(claimed within d days) with Greenwood SEs, and what the bucket
   hazards predict for the same players.

    python -m scripts.check_claims
    python -m scripts.check_claims --by rate --start 2026-10-05

Read-only: uses the committed state/ files (`git pull` first in the main checkout).
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as dt
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from clients.names import normalize_name
from config.league import MY_TEAM, TIMEZONE

LOCAL = ZoneInfo(TIMEZONE)
NHL_TIME = ZoneInfo("America/New_York")  # bot.common.NHL_TIME: a move's day is an NHL date
STATE = Path("state")
FA = "FA"
ME = "me"  # the log's owner for my team
SKATER_BUCKETS = ((1, 5), (6, 20), (21, 50), (51, None))
GOALIE_BUCKETS = ((1, 3), (4, 10), (11, None))
DAYS = (1, 2, 3, 7)
NAME_SHOWN = 4  # bot.ingest.TX_NAME_SHOWN: a name cut off at the screen's edge


# --- the moves -------------------------------------------------------------------

def tx_name(name: str) -> str:
    """bot.ingest._tx_name: "astolarz" from "Anthony Stolarz" or "A. Stolarz"."""
    first, *rest = normalize_name(name).split() or [""]
    return first[:1] + "".join(rest) if rest else first


def team_key(name: str) -> str:
    """A team as the transaction keys spell it; my team is "me", as in the log."""
    if name in (ME, FA):
        return name
    key = normalize_name(name).replace(" ", "")
    return ME if key == normalize_name(MY_TEAM).replace(" ", "") else key


@dataclass(frozen=True)
class Move:
    at: dt.datetime  # aware
    team: str  # team_key
    kind: str  # "add" or "drop"
    name: str  # as the key shows it
    pid: int | None = None


def parse_moves(seen: dict) -> list[Move]:
    """Adds and drops from `transactions_seen` keys ("TIME|add/drop|team|added,dropped"),
    oldest first. Trades move players between teams, never to or from the free agents:
    left out."""
    out = []
    for key in seen:
        when, kind, teams_, names = key.split("|")
        at = dt.datetime.fromisoformat(when).replace(tzinfo=LOCAL)
        names_ = names.split(",")
        team = team_key(teams_.split(",")[0])
        if kind == "add":
            out += [Move(at, team, "add", n) for n in names_]
        elif kind == "drop":
            out += [Move(at, team, "drop", n) for n in names_]
        elif kind == "add/drop" and len(names_) == 2:  # the row lists the add first
            out += [Move(at, team, "add", names_[0]), Move(at, team, "drop", names_[1])]
    return sorted(out, key=lambda m: (m.at, m.kind == "add"))  # same minute: the drop frees the spot first


# --- the weekly log ----------------------------------------------------------------

@dataclass
class Week:
    date: dt.date
    owner: dict[int, str] = field(default_factory=dict)  # team_key or FA
    value: dict[int, float] = field(default_factory=dict)
    goalie: dict[int, bool] = field(default_factory=dict)
    pos: dict[int, str] = field(default_factory=dict)


def _f(x: str) -> float | None:
    return float(x) if x not in ("", None) else None


def load_log(rows: list[dict], by: str = "week") -> list[Week]:
    """The weekly log, oldest first: owners and each player's value (`week`: week_xfp;
    `rate`: points a game x durability, a goalie's points a start x start share)."""
    weeks_: dict[str, Week] = {}
    for r in rows:
        w = weeks_.setdefault(r["week"], Week(dt.date.fromisoformat(r["date"])))
        pid = int(r["id"])
        w.owner[pid] = team_key(r["owner"])
        w.goalie[pid] = r["pos"] == "G"
        w.pos[pid] = r["pos"]
        if by == "week":
            v = _f(r.get("week_xfp", ""))
        elif r["pos"] == "G":
            v = (_f(r.get("xfp_start", "")) or 0.0) * (_f(r.get("start_share", "")) or 0.0) or None
        else:
            v = (_f(r.get("xfp", "")) or 0.0) * (_f(r.get("durability", "")) or 1.0) or None
        if v is not None:
            w.value[pid] = v
    return sorted(weeks_.values(), key=lambda w: w.date)


def my_adds(state: dict, moves: list[Move]) -> list[Move]:
    """My adds from the adds ledger that no Transactions row shows (read off a roster
    page or a Done tap), as moves at noon of their NHL day."""
    shown = {(m.pid, m.at.astimezone(NHL_TIME).date()) for m in moves if m.team == ME and m.kind == "add"}
    out = []
    for a in state.get("adds", []):
        day = dt.date.fromisoformat(a["date"])
        if a.get("id") and not any((a["id"], day + dt.timedelta(days=k)) in shown for k in range(-2, 3)):
            out.append(Move(dt.datetime.combine(day, dt.time(12), NHL_TIME), ME, "add", a.get("name", ""), a["id"]))
    return out


# --- names to ids ------------------------------------------------------------------

def registry_keys(names: dict[int, str]) -> dict[str, set[int]]:
    """Each player under his transaction name, and under first name + last ("jjpeterka":
    the website writes "J. J. Peterka", the registry "JJ Peterka")."""
    keys: dict[str, set[int]] = defaultdict(set)
    for pid, name in names.items():
        keys[tx_name(name)].add(pid)
        parts = normalize_name(name).split()
        if len(parts) > 1:
            keys[parts[0] + parts[-1]].add(pid)
    return keys


def candidates(name: str, keys: dict[str, set[int]]) -> set[int]:
    if name in keys:
        return set(keys[name])
    if len(name) < NAME_SHOWN:
        return set()
    return {pid for k, ids in keys.items() if k.startswith(name) or (len(k) >= NAME_SHOWN and name.startswith(k))
            for pid in ids}


def _log_owner(log: list[Week], pid: int, day: dt.date, after: bool) -> str | None:
    """His owner in the nearest log before (or after) `day`."""
    seq = [w for w in log if (w.date > day if after else w.date <= day)]
    seq = seq if after else seq[::-1]
    return next((w.owner[pid] for w in seq if pid in w.owner), None)


def resolve(moves: list[Move], keys: dict[str, set[int]], log: list[Week]) -> tuple[list[Move], list[Move]]:
    """Each move with its player's id; a name two players share goes to the one whose
    owners in the logs either side fit the move (an add: free before, that team after;
    a drop: that team before, free after), else to the one in more logs. Returns the
    resolved moves and the ones no player fits."""
    done, missed = [], []
    in_logs = Counter(pid for w in log for pid in w.owner)
    for m in moves:
        ids = candidates(m.name, keys)
        if not ids:
            missed.append(m)
            continue
        day = m.at.astimezone(NHL_TIME).date()
        before, after = (FA, m.team) if m.kind == "add" else (m.team, FA)

        def fit(pid: int) -> tuple:
            return ((_log_owner(log, pid, day, False) == before) + (_log_owner(log, pid, day, True) == after),
                    in_logs[pid])
        done.append(Move(m.at, m.team, m.kind, m.name, max(sorted(ids), key=fit)))
    return done, missed


# --- who is free, when ---------------------------------------------------------------

SNAPSHOT_HOUR = dt.time(12, 0)  # the Monday log's run, UTC (runs from 09 UTC): its owners as of then
SNAPSHOT_LAG = dt.timedelta(days=3)  # a log that disagrees with a move this recent hadn't heard of it yet


def snapshot_time(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, SNAPSHOT_HOUR, dt.timezone.utc)


class Owners:
    """Each player's owner at any moment: the newer of his latest move and the latest
    Monday log before it (the log catches moves no Transactions screenshot showed, like
    my adds read off a roster page; a log that disagrees with a move made in the
    SNAPSHOT_LAG before it is the one behind). Before both: what his first move implies,
    else the first log's owner."""

    def __init__(self, moves: list[Move], log: list[Week]):
        self.log = log
        self.log_times = [snapshot_time(w.date) for w in log]
        self.moves: dict[int, list[Move]] = defaultdict(list)
        for m in moves:
            if m.pid is not None:
                self.moves[m.pid].append(m)
        self.times = {pid: [m.at for m in ms] for pid, ms in self.moves.items()}

    def _logged(self, pid: int, when: dt.datetime) -> tuple[dt.datetime, str] | None:
        i = bisect.bisect_right(self.log_times, when)
        for j in range(i - 1, -1, -1):
            if pid in self.log[j].owner:
                return self.log_times[j], self.log[j].owner[pid]
        return None

    def at(self, pid: int, when: dt.datetime) -> str | None:
        ms = self.moves.get(pid, [])
        i = bisect.bisect_left(self.times.get(pid, []), when)  # moves strictly before `when`
        moved = (ms[i - 1].at, ms[i - 1].team if ms[i - 1].kind == "add" else FA) if i else None
        logged = self._logged(pid, when)
        if moved and logged:
            if logged[0] > moved[0] + SNAPSHOT_LAG and logged[1] != moved[1]:
                return logged[1]
            return moved[1]
        if moved or logged:
            return (moved or logged)[1]
        if ms:
            return FA if ms[0].kind == "add" else ms[0].team
        later = next((w.owner[pid] for w in self.log if pid in w.owner), None)
        return later


def log_agreement(moves: list[Move], log: list[Week]) -> tuple[int, int]:
    """How often the moves alone (no log) put a player free or not as the next Monday's
    log does: (agree, compared), over players with a move before that log."""
    owners = Owners(moves, [])
    agree = n = 0
    for w in log:
        t = snapshot_time(w.date)
        for pid, owner in w.owner.items():
            if any(m.at < t for m in owners.moves.get(pid, [])):
                n += 1
                agree += (owners.at(pid, t) == FA) == (owner == FA)
    return agree, n


def day_start(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(), NHL_TIME)


def week_for(log: list[Week], day: dt.date) -> Week:
    """The latest Monday log with values on or before `day` (the first with values,
    before any: week 1's has no week_xfp, so its days take week 2's)."""
    valued = [w for w in log if w.value] or log
    i = bisect.bisect_right([w.date for w in valued], day)
    return valued[max(i - 1, 0)]


def bucket_name(rank: int | None, goalie: bool) -> str:
    if rank is None:
        return "G unvalued" if goalie else "unvalued"
    for lo, hi in (GOALIE_BUCKETS if goalie else SKATER_BUCKETS):
        if rank >= lo and (hi is None or rank <= hi):
            label = f"{lo}-{hi}" if hi else f"{lo}+"
            return f"G {label}" if goalie else label
    raise ValueError(rank)


def ranks(pool: list[int], wk: Week) -> dict[int, tuple[int | None, bool]]:
    """Each free agent's rank among the free agents by value, skaters and goalies apart."""
    out = {}
    for goalie in (False, True):
        group = [p for p in pool if wk.goalie.get(p, False) == goalie]
        valued = sorted((p for p in group if p in wk.value), key=lambda p: (-wk.value[p], p))
        out.update({p: (i + 1, goalie) for i, p in enumerate(valued)})
        out.update({p: (None, goalie) for p in group if p not in wk.value})
    return out


@dataclass
class FADay:
    day: dt.date
    pid: int
    rank: int | None
    goalie: bool
    claimed: bool  # added by another team that NHL day
    mine: bool  # added by me that day (no claim, and gone from the pool)
    pos: str = ""

    @property
    def bucket(self) -> str:
        return bucket_name(self.rank, self.goalie)


def fa_days(moves: list[Move], log: list[Week], start: dt.date, end: dt.date) -> list[FADay]:
    """Every (NHL day, free agent at its first minute) from `start` to `end`, with his
    rank that morning and whether another team added him that day. Only players in the
    log (valued or not) are in the pool: the rest are the call-ups no log saw."""
    owners = Owners(moves, log)
    known = {pid for w in log for pid in w.owner}
    added: dict[tuple[dt.date, int], str] = {}
    for m in moves:
        if m.kind == "add" and m.pid is not None:
            added.setdefault((m.at.astimezone(NHL_TIME).date(), m.pid), m.team)
    rows = []
    day = start
    while day <= end:
        t0 = day_start(day)
        pool = [p for p in known if owners.at(p, t0) == FA]
        wk = week_for(log, day)
        for pid, (rank, goalie) in ranks(pool, wk).items():
            team = added.get((day, pid))
            rows.append(FADay(day, pid, rank, goalie, team not in (None, ME), team == ME, wk.pos.get(pid, "")))
        day += dt.timedelta(days=1)
    return rows


# --- statistics ----------------------------------------------------------------------

def _poisson_cdf(k: int, mu: float) -> float:
    term = total = math.exp(-mu)
    for i in range(1, k + 1):
        term *= mu / i
        total += term
    return total


def poisson_interval(k: int, exposure: float, level: float = 0.95) -> tuple[float, float]:
    """Exact (Garwood) interval for a rate: k events in `exposure`."""
    a = (1 - level) / 2

    def solve(f, lo=0.0, hi=None):
        hi = hi or max(10.0, 5.0 * (k + 5))
        for _ in range(200):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if f(mid) else (lo, mid)
        return (lo + hi) / 2
    lower = 0.0 if k == 0 else solve(lambda mu: 1 - _poisson_cdf(k - 1, mu) < a)
    upper = solve(lambda mu: _poisson_cdf(k, mu) > a)
    return lower / exposure, upper / exposure


MONDAY_PLAN = (6, 12)  # Helsinki hours of an NHL Monday before its noon plan (the day starts ~07)
CONFIRM_WAIT = (9, 21)  # Helsinki hours: the morning's plan to the goalie news hours (19-22)


def day_share(adds: list[Move], hours: tuple[int, int]) -> float:
    """The share of adds made between these Helsinki hours (one NHL day runs ~07-07 there)."""
    if not adds:
        return 0.0
    return sum(hours[0] <= m.at.astimezone(LOCAL).hour < hours[1] for m in adds) / len(adds)


def p_within(h: float, days: float) -> float:
    return 1 - math.exp(-h * days)


def hazard_table(rows: list[FADay], key=lambda r: r.bucket) -> dict[str, dict]:
    """Per group: claims, free-agent days, distinct players, the daily hazard and its interval."""
    groups: dict[str, list[FADay]] = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    out = {}
    for g, rs in groups.items():
        k, n = sum(r.claimed for r in rs), len(rs)
        lo, hi = poisson_interval(k, n)
        out[g] = {"claims": k, "days": n, "players": len({r.pid for r in rs}), "h": k / n, "lo": lo, "hi": hi,
                  "claimed_players": len({r.pid for r in rs if r.claimed})}
    return out


def kaplan_meier(spells: list[tuple[float, bool]]) -> list[tuple[float, float, float, int]]:
    """(time, S(t), Greenwood SE, at risk) at each event time; `spells` are
    (time, claimed?) with False for censored."""
    times = sorted({t for t, e in spells if e})
    s, var_sum, out = 1.0, 0.0, []
    for t in times:
        n = sum(1 for u, _ in spells if u >= t)
        d = sum(1 for u, e in spells if e and u == t)
        s *= 1 - d / n
        var_sum += d / (n * (n - d)) if n > d else float("inf")
        out.append((t, s, s * math.sqrt(var_sum) if math.isfinite(var_sum) else float("nan"), n))
    return out


def km_at(curve, t: float) -> tuple[float, float]:
    """P(claimed by t) and its SE from a Kaplan-Meier curve."""
    s, se = 1.0, 0.0
    for u, su, seu, _ in curve:
        if u <= t:
            s, se = su, seu
    return 1 - s, se


# --- signals and suggestions ----------------------------------------------------------

def first_claim(moves: list[Move], pid: int, after: dt.datetime) -> Move | None:
    """The first add of him at or after `after` (by anyone)."""
    return next((m for m in moves if m.pid == pid and m.kind == "add" and m.at >= after), None)


def follow(moves: list[Move], owners: Owners, items: list[tuple[int, dt.datetime]], end: dt.datetime) -> list[dict]:
    """For each (player, time) with him a free agent then: who added him first after
    it, and how many hours later; a spell to `end` if nobody did."""
    out = []
    for pid, t0 in items:
        if owners.at(pid, t0) != FA:
            out.append({"pid": pid, "t0": t0, "status": f"not free ({owners.at(pid, t0)})", "hours": None,
                        "claimed": None})
            continue
        m = first_claim(moves, pid, t0)
        if m and m.at <= end:
            hours = (m.at - t0).total_seconds() / 3600
            out.append({"pid": pid, "t0": t0, "hours": hours, "claimed": m.team != ME,
                        "status": "added by me" if m.team == ME else f"claimed by {m.team}"})
        else:
            out.append({"pid": pid, "t0": t0, "hours": (end - t0).total_seconds() / 3600, "claimed": False,
                        "status": "still free"})
    return out


def _rec_time(rec_id: str) -> dt.datetime | None:
    """ "add-2026-10-05-0241-..." -> its run's time (UTC, bot/weekly.py)."""
    parts = rec_id.split("-")
    try:
        return dt.datetime.strptime("-".join(parts[1:5]), "%Y-%m-%d-%H%M").replace(tzinfo=dt.timezone.utc)
    except (ValueError, IndexError):
        return None


def suggestions(state: dict, board: dict | None) -> dict[int, tuple[dt.datetime, str]]:
    """Each add the plan proposed -> the first time we know it did, and his name."""
    first: dict[int, tuple[dt.datetime, str]] = {}

    def note(pid, at, name):
        if pid and at and (pid not in first or at < first[pid][0]):
            first[pid] = (at, name or first.get(pid, (None, ""))[1])
    for d in state.get("decisions", []):
        if d.get("type") == "add" and d.get("add"):
            note(int(d["add"]), _rec_time(d["rec_id"]), d.get("add_name"))
    for rec_id, rec in state.get("pending", {}).items():
        if rec.get("type") == "add" and rec.get("add"):
            note(int(rec["add"]["id"]), _rec_time(rec_id), rec["add"].get("name"))
    for key, f in state.get("move_forecasts", {}).items():
        add = int(key.split(":")[0])
        note(add, dt.datetime.fromisoformat(f["at"]), None)
    for m in (state.get("plan") or {}).get("moves", []):
        note(int(m["add"]["id"]), dt.datetime.fromisoformat(state["plan"]["at"]), m["add"].get("name"))
    if board:
        at = dt.datetime.fromisoformat(board["at"])
        for m in board.get("plan", {}).get("moves", []):
            add = int(m["key"].split(":")[0])
            note(add, at, None)
    return first


# --- the report ----------------------------------------------------------------------

def _fmt_p(h: float, lo: float, hi: float, d: int) -> str:
    return f"{100 * p_within(h, d):4.0f}% ({100 * p_within(lo, d):.0f}-{100 * p_within(hi, d):.0f})"


def _order(g: str) -> tuple:
    goalie = g.startswith("G")
    num = g.split()[-1].split("-")[0].rstrip("+")
    return (goalie, num.isdigit() and int(num) or 999)


def report(rows: list[FADay], moves: list[Move], missed: list[Move], log: list[Week], state: dict,
           board: dict | None, names: dict[int, str], end: dt.datetime) -> list[str]:
    lines = []
    others = [m for m in moves if m.kind == "add" and m.team != ME]
    start, last = rows[0].day, rows[-1].day
    in_window = [m for m in others if start <= m.at.astimezone(NHL_TIME).date() <= last]
    claims = sum(r.claimed for r in rows)
    n_days = (last - start).days + 1
    lines.append(f"Window {start} - {last} ({n_days} NHL days). The other 15 teams' adds in it: {len(in_window)} "
                 f"({7 * len(in_window) / n_days:.1f} a week); {claims} of free agents in the log's pool "
                 f"(the rest: players no Monday log listed, or a name no player fits).")
    lines.append(f"Names no player fits (whole season): {len(missed)} of {len(moves)} adds and drops"
                 + (f": {', '.join(sorted({m.name for m in missed}))}" if missed else ""))
    agree, n = log_agreement(moves, log)
    lines.append(f"The moves alone agree with the Monday logs on who is free {agree} of {n} times "
                 f"({100 * agree / max(n, 1):.1f}%; players with a move before the log).")
    lines.append("")
    lines.append("1. Daily hazard of a claim by another team, by our rank among the free agents that morning")
    lines.append(f"   {'bucket':10} {'claims':>6} {'FA-days':>7} {'players':>7} {'claimed':>7} "
                 f"{'per day (95%)':>20}   " + "  ".join(f"{'P(<=' + str(d) + 'd)':>15}" for d in DAYS))
    table = hazard_table(rows)
    for g in sorted(table, key=_order):
        t = table[g]
        lines.append(f"   {g:10} {t['claims']:6} {t['days']:7} {t['players']:7} {t['claimed_players']:7} "
                     f"{100 * t['h']:6.2f}% ({100 * t['lo']:.2f}-{100 * t['hi']:.2f})   "
                     + "  ".join(f"{_fmt_p(t['h'], t['lo'], t['hi'], d):>15}" for d in DAYS))
    sk = hazard_table([r for r in rows if not r.goalie and r.rank is not None and r.rank <= 50],
                      key=lambda r: "skaters 1-50")
    gl = hazard_table([r for r in rows if r.goalie], key=lambda r: "all goalies")
    for t_ in (sk, gl):
        for g, t in t_.items():
            lines.append(f"   {g:10} {t['claims']:6} {t['days']:7} {t['players']:7} {t['claimed_players']:7} "
                         f"{100 * t['h']:6.2f}% ({100 * t['lo']:.2f}-{100 * t['hi']:.2f})   "
                         + "  ".join(f"{_fmt_p(t['h'], t['lo'], t['hi'], d):>15}" for d in DAYS))
    pos = hazard_table([r for r in rows if not r.goalie and r.rank is not None and r.rank <= 50],
                       key=lambda r: r.pos)
    lines.append("   Top-50 skaters by position: " + "  ".join(
        f"{g} {t['claims']}/{t['days']} ({100 * t['h']:.1f}%)" for g, t in sorted(pos.items())))
    lines.append("   P(<=d) assumes the bucket's hazard holds and is the same for each of its players "
                 "(a spread across players makes the near term likelier for the hot ones: see 3 and 4).")
    lines.append("")
    lines.append("   Top-20 skaters and top-3 goalies by weekday (claims / FA-days):")
    top = [r for r in rows if r.rank is not None and r.rank <= (3 if r.goalie else 20)]
    wd = hazard_table(top, key=lambda r: r.day.strftime("%a"))
    lines.append("   " + "  ".join(f"{d} {wd[d]['claims']}/{wd[d]['days']} ({100 * wd[d]['h']:.1f}%)"
                                   for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun") if d in wd))
    order = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    others_all = [m for m in moves if m.kind == "add" and m.team != ME]
    mondays = [m for m in others_all if m.at.astimezone(NHL_TIME).date().weekday() == 0]
    early = day_share(mondays, MONDAY_PLAN)
    lines.append(f"   Waiting for Monday's plan (noon Helsinki; {100 * early:.0f}% of Monday's claims come before it): "
                 "P(claimed first), from the morning of each day, at these weekday hazards")
    cells = []
    for i, d in enumerate(order[1:], 1):
        days_ = [(x, 1.0) for x in order[i:] if x in wd] + [("Mon", early)]
        cum = sum(f * wd[x]["h"] for x, f in days_)
        se = math.sqrt(sum(f * f * wd[x]["claims"] / wd[x]["days"] ** 2 for x, f in days_))
        cells.append(f"from {d} {100 * (1 - math.exp(-cum)):.0f}% +-{100 * math.exp(-cum) * se:.0f}")
    lines.append("   " + "  ".join(cells))
    lines.append("")
    lines.append("2. When the other teams add (all their adds this season, Helsinki time)")
    hours = Counter(m.at.astimezone(LOCAL).hour // 3 * 3 for m in others)
    lines.append("   " + "  ".join(f"{h:02d}-{h + 3:02d}h {hours[h]}" for h in range(0, 24, 3)))
    mon = Counter(m.at.astimezone(LOCAL).hour // 3 * 3 for m in others
                  if m.at.astimezone(NHL_TIME).date().weekday() == 0)
    lines.append("   Mondays: " + "  ".join(f"{h:02d}-{h + 3:02d}h {mon[h]}" for h in range(0, 24, 3)))
    share = day_share(others, CONFIRM_WAIT)
    lines.append(f"   Share of an NHL day's claims between {CONFIRM_WAIT[0]:02d}h and {CONFIRM_WAIT[1]:02d}h Helsinki "
                 f"(the morning plan to the evening's confirmed starters): {100 * share:.0f}%")
    days_ = Counter(m.at.astimezone(NHL_TIME).date().strftime("%a") for m in others)
    lines.append("   by NHL day: " + "  ".join(f"{d} {days_[d]}" for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat",
                                                                            "Sun")))
    lines.append("")
    owners = Owners(moves, log)
    alerted = (state.get("watch") or {}).get("alerted", {})
    items, kinds = [], []
    for key, day in alerted.items():
        pid, kind = key.split(":")
        # the run flags him during that NHL day: from its morning, as the plan would see it
        items.append((int(pid), day_start(dt.date.fromisoformat(day)) + dt.timedelta(hours=8)))
        kinds.append(kind)
    followed = follow(moves, owners, items, end)
    lines.append("3. Breakout-watch signals (gm_state.watch.alerted: the last day each player and kind was "
                 "flagged): claimed by another team within d days")
    by_kind: dict[str, list[dict]] = defaultdict(list)
    for kind, f in zip(kinds, followed):
        if f["claimed"] is not None:
            by_kind[kind].append(f)
            by_kind["all"].append(f)
    for kind in sorted(by_kind, key=lambda k: (k == "all", k)):
        fs = by_kind[kind]
        curve = kaplan_meier([(f["hours"] / 24, f["claimed"]) for f in fs])
        cells = []
        for d in DAYS:
            p, se = km_at(curve, d)
            cells.append(f"{100 * p:4.0f}% +-{100 * se:.0f}")
        lines.append(f"   {kind:9} n={len(fs):3} claimed {sum(f['claimed'] for f in fs):3}, added by me "
                     f"{sum(f['status'] == 'added by me' for f in fs)}   "
                     + "  ".join(f"<={d}d {c}" for d, c in zip(DAYS, cells)))
    lines.append(f"   ({sum(f['claimed'] is None for f in followed)} flags on players not free then, by the "
                 "moves: left out)")
    lines.append("")
    lines.append("4. The plan's own suggestions: each add from the first time we know it was proposed "
                 "(Helsinki), his rank bucket then, Nico's taps on its cards, what happened first")
    sugg = suggestions(state, board)
    items = sorted(((pid, at) for pid, (at, _) in sugg.items()), key=lambda x: x[1])
    followed = follow(moves, owners, items, end)
    table_h = hazard_table(rows)
    predicted = []
    for f in followed:
        nm = names.get(f["pid"]) or sugg[f["pid"]][1] or str(f["pid"])
        day = f["t0"].astimezone(NHL_TIME).date()
        wk = week_for(log, day)
        pool = [p for p in {q for w in log for q in w.owner} if owners.at(p, day_start(day)) == FA]
        rank, goalie = ranks(pool, wk).get(f["pid"], (None, wk.goalie.get(f["pid"], False)))
        b = bucket_name(rank, goalie)
        if f["claimed"] is not None and b in table_h:
            predicted.append(table_h[b]["h"])
        hrs = f"{f['hours']:6.0f} h" if f["hours"] is not None else "       "
        tapped = ",".join(sorted({d["decision"] for d in state.get("decisions", [])
                                  if d.get("type") == "add" and d.get("add") == f["pid"]})) or "-"
        lines.append(f"   {f['t0'].astimezone(LOCAL):%d %b %H:%M}  {nm[:24]:24} {b:10} {tapped:10} "
                     f"{f['status']:28} {hrs}")
    spells = [(f["hours"] / 24, f["claimed"]) for f in followed if f["claimed"] is not None]
    curve = kaplan_meier(spells)
    lines.append(f"   {len(spells)} suggested free agents: {sum(e for _, e in spells)} claimed by another team, "
                 f"{sum(f['status'] == 'added by me' for f in followed)} added by me first, "
                 f"{sum(f['status'] == 'still free' for f in followed)} still free.")
    cells = []
    for d in DAYS:
        p, se = km_at(curve, d)
        at_risk = sum(1 for t, _ in spells if t >= d)
        exp_p = sum(p_within(h, d) for h in predicted) / len(predicted) if predicted else float("nan")
        cells.append(f"<={d}d {100 * p:.0f}% +-{100 * se:.0f} (at risk {at_risk}; buckets say {100 * exp_p:.0f}%)")
    lines.append("   Kaplan-Meier: " + "; ".join(cells))
    return lines


def load_state(root: Path = STATE) -> tuple[dict, dict | None]:
    state = json.loads((root / "ledger.json").read_text(encoding="utf-8"))
    gm = json.loads((root / "gm_state.json").read_text(encoding="utf-8"))
    for k in ("pending", "plan", "watch"):
        state[k] = gm.get(k)
    board_file = root / "board.json"
    board = json.loads(board_file.read_text(encoding="utf-8")) if board_file.exists() else None
    return state, board


def player_names(root: Path, log_rows: list[dict], state: dict) -> dict[int, str]:
    names = {int(r["id"]): r["name"] for r in log_rows}
    league = json.loads((root / "league.json").read_text(encoding="utf-8"))
    for t in league["teams"].values():
        names.update({p["id"]: p["name"] for p in t["players"]})
    roster = json.loads((root / "roster.json").read_text(encoding="utf-8"))
    names.update({p["id"]: p["name"] for p in roster["players"]})
    names.update({int(k): v["name"] for k, v in state.get("my_players", {}).items()})
    names.update({p["id"]: p["name"] for p in state.get("draft_roster", [])})
    names.update({a["id"]: a["name"] for a in state.get("adds", []) if a.get("id")})
    return names


def main_() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--by", choices=("week", "rate"), default="week",
                        help="rank by the week's expected points (default) or points a game x durability")
    parser.add_argument("--start", default="2026-10-05", help="first NHL day (week 1's log has no week_xfp)")
    parser.add_argument("--state", default=str(STATE))
    args = parser.parse_args()
    root = Path(args.state)
    with open(root / "xfp_log.csv", newline="", encoding="utf-8") as fh:
        log_rows = list(csv.DictReader(fh))
    log = load_log(log_rows, args.by)
    state, board = load_state(root)
    names = player_names(root, log_rows, state)
    moves, missed = resolve(parse_moves(state["transactions_seen"]), registry_keys(names), log)
    moves = sorted(moves + my_adds(state, moves), key=lambda m: (m.at, m.kind == "add"))
    league = json.loads((root / "league.json").read_text(encoding="utf-8"))
    end = dt.datetime.fromisoformat(league["moves_through"]).replace(tzinfo=LOCAL)
    last = end.astimezone(NHL_TIME).date() - dt.timedelta(days=1)  # the last whole NHL day the moves cover
    rows = fa_days(moves, log, dt.date.fromisoformat(args.start), last)
    print(f"Ranked by {'week_xfp' if args.by == 'week' else 'points a game x durability'}; moves through "
          f"{league['moves_through']} (Helsinki).")
    print("\n".join(report(rows, moves, missed, log, state, board, names, end)))


if __name__ == "__main__":
    main_()
