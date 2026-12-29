"""
ESPN read client: league connection, matchup, roster, pending moves, waiver wire.

Two corrections to the original FFB_Monitor.py, both verified against the
installed espn-api source (0.46.x):

1. Header spoofing. The original set `espn_api.base_league.BaseLeague.headers`,
   but no code in espn-api reads that attribute -- every request goes through
   `requests.get(..., headers=<per-call>)` inside espn_api/requests/espn_requests.py.
   The patch was a silent no-op. We now swap that module's `requests` reference
   for a Session carrying browser headers, so every espn-api call actually sends them.

2. "% Add velocity". espn-api's Player object has no `percent_change` attribute,
   so `getattr(p, "percent_change", 0.0)` was always 0 and the "velocity sort"
   silently fell back to % owned. We read `ownership.percentChange` straight from
   the kona_player_info payload instead.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import requests as _requests
import espn_api.requests.espn_requests as _espn_requests_mod

from .auth import sanitize_cookies
from .config import Settings

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://fantasy.espn.com/",
    "Origin": "https://fantasy.espn.com",
}


class _HeaderedRequests:
    """Drop-in for the `requests` module inside espn_api that adds browser headers."""

    def __init__(self):
        self._session = _requests.Session()
        self._session.headers.update(BROWSER_HEADERS)

    def get(self, url, params=None, headers=None, cookies=None, **kwargs):
        kwargs.setdefault("timeout", 30)
        return self._session.get(url, params=params, headers=headers, cookies=cookies, **kwargs)

    def __getattr__(self, name):
        return getattr(_requests, name)


_espn_requests_mod.requests = _HeaderedRequests()

from espn_api.football import League  # noqa: E402  (import after patch on purpose)
from espn_api.football.constant import POSITION_MAP, PRO_TEAM_MAP  # noqa: E402

SLOT_NAMES = {k: v for k, v in POSITION_MAP.items() if isinstance(k, int)}
SLOT_NAMES[23] = "FLEX"
BENCH_SLOT, IR_SLOT = 20, 21
NON_STARTING_SLOTS = {BENCH_SLOT, IR_SLOT, 22}
DEFAULT_POSITION = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "D/ST"}
FA_POSITION_SLOTS = {"QB": 0, "RB": 2, "WR": 4, "TE": 6, "D/ST": 16, "K": 17}

STATUS_SHORT = {
    "ACTIVE": "", "NORMAL": "", None: "", "": "",
    "QUESTIONABLE": "Q", "DOUBTFUL": "D", "OUT": "O", "INJURY_RESERVE": "IR",
    "SUSPENSION": "SSPD", "DAY_TO_DAY": "DTD", "PROBABLE": "P",
}
UNSTARTABLE = {"O", "IR", "SSPD"}


class EspnError(RuntimeError):
    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind  # auth | config | error


def connect(settings: Settings):
    if settings.missing:
        raise EspnError(f"Missing in .env: {', '.join(settings.missing)}", "config")
    s2, swid = sanitize_cookies(settings.espn_s2, settings.swid)
    try:
        league = League(league_id=int(settings.league_id), year=int(settings.season),
                        espn_s2=s2, swid=swid)
    except Exception as exc:  # espn-api raises ESPNAccessDenied / ESPNInvalidLeague / generic
        name = type(exc).__name__
        kind = "auth" if "Access" in name or "401" in str(exc) else "error"
        raise EspnError(f"{name}: {exc}", kind) from exc

    team = next((t for t in league.teams if t.team_id == int(settings.team_id)), None)
    if team is None:
        roster = ", ".join(f"{t.team_id}={t.team_name}" for t in league.teams)
        raise EspnError(f"Team {settings.team_id} not in league {settings.league_id}. Teams: {roster}", "config")
    return league, team


# ----------------------------------------------------------------------------- helpers

def _raw(league, views, **params) -> dict:
    p = {"view": views}
    p.update(params)
    return league.espn_request.league_get(params=p)


def _projection_from_raw(player: dict, scoring_period: int) -> float:
    for st in player.get("stats", []) or []:
        if st.get("scoringPeriodId") == scoring_period and st.get("statSourceId") == 1:
            return round(float(st.get("appliedTotal", 0.0) or 0.0), 2)
    return 0.0


def _pos_for(player: dict) -> str:
    pos = DEFAULT_POSITION.get(player.get("defaultPositionId"))
    if pos:
        return pos
    for slot in player.get("eligibleSlots", []):
        if slot in SLOT_NAMES and slot not in NON_STARTING_SLOTS:
            return SLOT_NAMES[slot]
    return "?"


def _status_code(raw_status) -> str:
    return STATUS_SHORT.get(raw_status, str(raw_status or "")[:4].upper())


def _pro_schedule(league, week) -> dict:
    """{proTeamId: (oppProTeamId, kickoff_epoch_ms, is_home)} for one scoring period.

    Read from the raw pro schedule because espn-api's _get_pro_schedule drops home/away.
    The payload covers the whole season, so it's fetched once per league object.
    """
    try:
        cache = league.__dict__.setdefault("_ffb_pro_schedule", None)
        if cache is None:
            cache = league.espn_request.get_pro_schedule()
            league.__dict__["_ffb_pro_schedule"] = cache
        out = {}
        for team in cache.get("settings", {}).get("proTeams", []):
            games = (team.get("proGamesByScoringPeriod") or {}).get(str(week)) or []
            if team.get("id") and games:
                g = games[0]
                home = team["id"] == g.get("homeProTeamId")
                out[team["id"]] = (g.get("awayProTeamId") if home else g.get("homeProTeamId"), g.get("date"), home)
        return out
    except Exception:
        return {}


def _opp_label(sched) -> str:
    """'DET' when home, '@DET' when away, 'BYE' when no game."""
    if not sched:
        return "BYE"
    return ("" if sched[2] else "@") + PRO_TEAM_MAP.get(sched[0], "?")


def _kickoff(sched) -> str:
    """Kickoff in UTC, e.g. 'Sun 17:00 UTC' (same on every machine, no timezone guessing)."""
    if not sched or not sched[1]:
        return ""
    return datetime.fromtimestamp(sched[1] / 1000, tz=timezone.utc).strftime("%a %H:%M UTC")


TEAM_ALIASES = {"WAS": "WSH"}  # Sleeper -> ESPN abbreviations


def game_for(snap: dict, pro_team: str) -> dict:
    """{'opp': '@DET' | 'DET' | 'BYE', 'kickoff': 'Sun 17:00 UTC'} for an NFL team in this snapshot's week."""
    team = TEAM_ALIASES.get(pro_team, pro_team)
    return (snap.get("pro_games") or {}).get(team, {"opp": "", "kickoff": ""})


POS_TO_ID = {v: k for k, v in DEFAULT_POSITION.items()}


def positional_ratings(league, week) -> tuple[dict, str]:
    """{pos_id(str): {opp_team_id(str): {"rank", "avg"}}} plus a direction check.

    ESPN's opponent rank: 1 = allows the FEWEST fantasy points to that position (toughest),
    32 = the most (easiest). espn-api keeps only the rank; we keep ESPN's points-allowed
    average too, and verify the direction from it every run instead of trusting a convention.
    """
    try:
        data = league.espn_request.league_get(params={"view": "mPositionalRatings", "scoringPeriodId": week})
    except Exception as exc:
        return {}, f"unavailable ({exc})"
    out = {}
    for pos, rating in (data.get("positionAgainstOpponent", {}).get("positionalRatings", {}) or {}).items():
        out[str(pos)] = {str(t): {"rank": v.get("rank"), "avg": v.get("average")}
                         for t, v in (rating.get("ratingsByOpponent") or {}).items()}
    checks = []
    for teams in out.values():
        rows = sorted((v["rank"], v["avg"]) for v in teams.values() if v["rank"] and v["avg"] is not None)
        if len(rows) > 8:
            checks.append(rows[0][1] < rows[-1][1])
    if not checks:
        direction = "unverified"
    elif all(checks):
        direction = "verified: rank 1 allows the fewest points (toughest), 32 the most (easiest)"
    else:
        direction = "WARNING: ESPN ranks look inverted this run; read rank 1 as easiest"
    return out, direction


def schedule_ahead(league, snap: dict, players: list[dict], weeks: int = 4) -> dict:
    """Each player's next N games: opponent and ESPN's rank of that defense vs his position."""
    base = int(snap["meta"]["week"])
    ratings, direction = positional_ratings(league, snap["meta"]["scoring_period"])
    by_abbr = {v: k for k, v in PRO_TEAM_MAP.items()}
    sched = {w: _pro_schedule(league, w) for w in range(base, base + weeks)}
    out = {}
    for p in players:
        team_id = by_abbr.get(p.get("pro_team"))
        pos_id = str(POS_TO_ID.get(p.get("pos"), ""))
        games, ranks = [], []
        for w in range(base, base + weeks):
            g = sched[w].get(team_id) if team_id is not None else None
            if not g:
                games.append({"week": w, "opp": "BYE", "rank": None})
                continue
            r = ((ratings.get(pos_id) or {}).get(str(g[0])) or {}).get("rank")
            games.append({"week": w, "opp": _opp_label(g), "rank": r})
            if r:
                ranks.append(r)
        out[str(p["player_id"])] = {"games": games,
                                    "avg_rank": round(sum(ranks) / len(ranks), 1) if ranks else None}
    return {"weeks": list(range(base, base + weeks)), "direction": direction, "players": out}


def pro_games(league, week) -> dict:
    sched = _pro_schedule(league, week)
    games = {PRO_TEAM_MAP.get(tid, str(tid)): {"opp": _opp_label(g), "kickoff": _kickoff(g)} for tid, g in sched.items()}
    if sched:  # teams with no game this week are on bye
        for abbr in PRO_TEAM_MAP.values():
            if abbr not in games and abbr != "None":
                games[abbr] = {"opp": "BYE", "kickoff": ""}
    return games


# ----------------------------------------------------------------------------- snapshot

def build_snapshot(league, team, settings: Settings, fa_pool_per_pos: int = 75, week_offset: int = 0) -> dict:
    """week_offset=0: current week (writable). week_offset=1: next week, analysis only.

    espn-api's box_scores() silently clamps future weeks to the current week, so the
    next-week path builds the matchup from the league schedule and raw roster data.
    """
    status = _raw(league, "mStatus").get("status", {})
    current_sp = status.get("transactionScoringPeriod") or league.scoringPeriodId
    week = league.current_week + week_offset
    scoring_period = current_sp + week_offset

    settings_raw = _raw(league, "mSettings").get("settings", {})
    slot_counts = {
        int(k): int(v)
        for k, v in settings_raw.get("rosterSettings", {}).get("lineupSlotCounts", {}).items()
        if int(v) > 0 and int(k) not in NON_STARTING_SLOTS
    }

    if week_offset:
        matchup, roster = _next_week(league, team, week, scoring_period)
    else:
        matchup, box_players = _matchup(league, team, week)
        roster = _roster(league, team, scoring_period, box_players)
    league_rosters = _league_rosters(league, team, scoring_period, week, future=bool(week_offset))
    try:
        (pending_raw, pending_retired), pending_error = fetch_live_pending(
            league, team.team_id, status.get("transactionScoringPeriod"), with_retired=True), None
    except Exception as exc:  # writer refuses roster moves while this is unknown
        pending_raw, pending_retired, pending_error = [], [], str(exc)
    acq = settings_raw.get("acquisitionSettings") or {}
    faab = {"using": bool(acq.get("isUsingAcquisitionBudget")), "budget": acq.get("acquisitionBudget"),
            "spent": None}
    try:
        for t in _raw(league, "mTeam").get("teams", []):
            if t.get("id") == team.team_id:
                faab["spent"] = (t.get("transactionCounter") or {}).get("acquisitionBudgetSpent")
    except Exception:
        pass
    owners = [m.get("id", "") if isinstance(m, dict) else str(m) for m in (team.owners or [])]
    _, clean_swid = sanitize_cookies("", settings.swid)

    snap = {
        "meta": {
            "league_id": settings.league_id,
            "league_name": getattr(league.settings, "name", ""),
            "team_id": team.team_id,
            "team_name": team.team_name,
            "record": f"{team.wins}-{team.losses}" + (f"-{team.ties}" if getattr(team, "ties", 0) else ""),
            "standing": getattr(team, "standing", None),
            "season": settings.season,
            "week": week,
            "scoring_period": scoring_period,
            "current_week": league.current_week,
            "mode": "next" if week_offset else "current",
            "writable": not week_offset,
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        },
        "matchup": matchup,
        "roster": roster,
        "slot_counts": slot_counts,
        "league_rosters": league_rosters,
        "pro_games": pro_games(league, week),
        "pending_raw": pending_raw,
        "pending_retired": pending_retired,
        "pending": pending_transactions(league, team.team_id, pending_raw) if pending_error is None else
                   [{"type": "NOTICE", "status": "ERROR", "process_date": "", "partner": "", "incoming": [],
                     "outgoing": [], "note": f"Could not read pending moves: {pending_error}"}],
        "pending_error": pending_error,
        "faab": faab,
        "free_agents": free_agents(league, week, fa_pool_per_pos),
        "swid_owns_team": clean_swid.lower() in {o.lower() for o in owners} if owners else False,
    }
    snap["alerts"] = compute_alerts(snap)
    try:  # next 4 weeks for my roster, the free-agent pool and trade targets
        snap["schedule_ahead"] = schedule_ahead(league, snap, snap["roster"] + snap["free_agents"] + snap["league_rosters"])
    except Exception as exc:
        snap["schedule_ahead"] = {"weeks": [], "direction": f"unavailable ({exc})", "players": {}}
    return snap


def _league_rosters(league, my_team, scoring_period, week, future=False) -> list:
    """Every other team's roster (trade targets), tagged with the fantasy team that owns each player."""
    try:
        data = _raw(league, "mRoster", scoringPeriodId=scoring_period)
    except Exception:
        return []
    out = []
    for t in league.teams:
        if t.team_id == my_team.team_id:
            continue
        for p in _roster(league, t, scoring_period, {}, week=week, data=data, future=future):
            p.update(fantasy_team=t.team_name, fantasy_team_id=t.team_id)
            out.append(p)
    return out


def _starter_projection(roster: list) -> float:
    return round(sum(p["projected"] for p in roster
                     if p["slot_id"] not in NON_STARTING_SLOTS and not p["on_bye"] and p["status"] not in UNSTARTABLE), 2)


def _next_week(league, team, week, scoring_period):
    """Upcoming matchup: opponent from team.schedule, projections from each side's current starters."""
    out = {"opponent": "BYE / no matchup", "my_projected": 0.0, "opp_projected": 0.0,
           "my_score": 0.0, "opp_score": 0.0, "spread": 0.0, "is_playoff": False}
    data = _raw(league, "mRoster", scoringPeriodId=scoring_period)
    roster = _roster(league, team, scoring_period, {}, week=week, data=data, future=True)
    out["my_projected"] = _starter_projection(roster)

    matchup_period = next((int(mp) for mp, periods in (league.settings.matchup_periods or {}).items()
                           if week in periods), None)
    opp = None
    if matchup_period and 0 < matchup_period <= len(team.schedule or []):
        opp = team.schedule[matchup_period - 1]
    if opp is not None and getattr(opp, "team_id", None) not in (None, team.team_id):
        opp_roster = _roster(league, opp, scoring_period, {}, week=week, data=data, future=True)
        out.update(opponent=opp.team_name, opponent_id=opp.team_id, opp_projected=_starter_projection(opp_roster))
        out["note"] = "Projections use each team's current starters for next week."
    out["spread"] = round(out["my_projected"] - out["opp_projected"], 2)
    return out, roster


def _matchup(league, team, week):
    out = {"opponent": "BYE / no matchup", "my_projected": 0.0, "opp_projected": 0.0,
           "my_score": 0.0, "opp_score": 0.0, "spread": 0.0, "is_playoff": False}
    box_players = {}
    try:
        for m in league.box_scores(week=week):
            home_id = getattr(m.home_team, "team_id", m.home_team)
            away_id = getattr(m.away_team, "team_id", m.away_team)
            if team.team_id not in (home_id, away_id):
                continue
            mine_home = home_id == team.team_id
            opp_team = m.away_team if mine_home else m.home_team
            lineup = m.home_lineup if mine_home else m.away_lineup
            box_players = {p.playerId: p for p in lineup}
            out.update(
                opponent=getattr(opp_team, "team_name", "Opponent"),
                opponent_id=getattr(opp_team, "team_id", None),
                my_projected=round(float((m.home_projected if mine_home else m.away_projected) or 0), 2),
                opp_projected=round(float((m.away_projected if mine_home else m.home_projected) or 0), 2),
                my_score=round(float((m.home_score if mine_home else m.away_score) or 0), 2),
                opp_score=round(float((m.away_score if mine_home else m.home_score) or 0), 2),
                is_playoff=bool(getattr(m, "is_playoff", False)),
            )
            break
    except Exception as exc:
        out["error"] = f"Box score unavailable: {exc}"
    out["spread"] = round(out["my_projected"] - out["opp_projected"], 2)
    return out, box_players


def _roster(league, team, scoring_period, box_players, week=None, data=None, future=False) -> list:
    data = data if data is not None else _raw(league, "mRoster", scoringPeriodId=scoring_period)
    entries = next((t.get("roster", {}).get("entries", [])
                    for t in data.get("teams", []) if t.get("id") == team.team_id), [])
    schedule = _pro_schedule(league, week or league.current_week)
    roster = []
    for e in entries:
        ppe = e.get("playerPoolEntry", {}) or {}
        pl = ppe.get("player", {}) or {}
        pid = e.get("playerId") or pl.get("id")
        bp = box_players.get(pid)
        pro_id = pl.get("proTeamId", 0)
        sched = schedule.get(pro_id)
        opp = _opp_label(sched) if sched else (getattr(bp, "pro_opponent", None) if bp else None)
        if not opp or opp == "None":
            opp = "BYE"
        on_bye = bool(getattr(bp, "on_bye_week", False)) if bp else (pro_id not in schedule and bool(schedule))
        proj = getattr(bp, "projected_points", None) if bp else None
        if not proj:
            proj = _projection_from_raw(pl, scoring_period)
        raw_status = pl.get("injuryStatus") or e.get("injuryStatus")
        slot_id = e.get("lineupSlotId", BENCH_SLOT)
        roster.append({
            "player_id": pid,
            "name": pl.get("fullName", f"Player {pid}"),
            "pos": _pos_for(pl),
            "pro_team": PRO_TEAM_MAP.get(pro_id, "FA"),
            "opponent": "BYE" if on_bye else opp,
            "kickoff": "" if on_bye else _kickoff(sched),
            "kickoff_ms": None if (on_bye or not sched) else sched[1],
            "opp_id": None if (on_bye or not sched) else sched[0],
            "on_bye": on_bye,
            "slot_id": slot_id,
            "slot": SLOT_NAMES.get(slot_id, str(slot_id)),
            "eligible_slot_ids": [s for s in pl.get("eligibleSlots", []) if isinstance(s, int)],
            "status_raw": raw_status or "ACTIVE",
            "status": _status_code(raw_status),
            "projected": round(float(proj or 0.0), 2),
            "actual": 0.0 if future else (round(float(getattr(bp, "points", 0.0) or 0.0), 2) if bp else 0.0),
            "locked": False if future else bool(ppe.get("lineupLocked", False)),
            "pct_owned": round(float((pl.get("ownership") or {}).get("percentOwned", 0) or 0), 1),
        })
    order = {s: i for i, s in enumerate([0, 2, 4, 6, 23, 3, 5, 7, 16, 17])}
    roster.sort(key=lambda r: (r["slot_id"] in NON_STARTING_SLOTS, r["slot_id"] == IR_SLOT,
                               order.get(r["slot_id"], 50), -r["projected"]))
    return roster


QUEUE_TYPES = ("WAIVER", "TRADE_PROPOSAL", "TRADE_ACCEPT", "TRADE_DECLINE", "TRADE_VETO", "TRADE_UPHOLD", "TRADE_ERROR")
LIVE_KINDS = ("WAIVER", "TRADE_PROPOSAL")


def unretired_pending(pending_body: dict | None, log_bodies: list[dict], team_id: int) -> list[dict]:
    """My team's live queued transactions (waiver claims, trade offers), as raw ESPN rows.

    ESPN serves the queue under view=mPendingTransactions as "pendingTransactions"; private leagues
    sometimes omit the key even when something is queued. So the transaction log (mTransactions2)
    is always folded in: a PENDING row is still live unless a later row (CANCEL / PROCESS) names it
    in relatedTransactionId, or the row reports a settled status. A trade offer counts when my team
    is on either side; an expired offer is not live. (Shapes per jwulff/fantasy-sports #109/#144.)
    """
    now_ms = time.time() * 1000
    queue = [r for r in ((pending_body or {}).get("pendingTransactions")
                         or (pending_body or {}).get("transactions") or []) if isinstance(r, dict)]
    log = [r for b in log_bodies for r in ((b or {}).get("transactions") or []) if isinstance(r, dict)]
    retired = {r.get("relatedTransactionId") for r in log + queue if r.get("relatedTransactionId")}

    def mine(r):
        if r.get("teamId") == team_id:
            return True
        return any(it.get("fromTeamId") == team_id or it.get("toTeamId") == team_id for it in r.get("items") or [])

    out, seen = [], set()
    for r in queue + log:
        rid = r.get("id")
        status = str(r.get("status") or "")
        if (not rid or rid in seen or r.get("type") not in LIVE_KINDS or status != "PENDING"
                or rid in retired or r.get("relatedTransactionId") or not mine(r)):
            continue
        if r.get("expirationDate") and r["expirationDate"] < now_ms:
            continue
        seen.add(rid)
        out.append(r)
    return out


def retired_ids(pending_body: dict | None, log_bodies: list[dict]) -> list[str]:
    """Transaction ids that a later CANCEL/PROCESS row names: those claims are settled."""
    rows = [r for b in [pending_body or {}] + list(log_bodies) for r in ((b or {}).get("pendingTransactions")
            or (b or {}).get("transactions") or []) if isinstance(r, dict)]
    return sorted({r["relatedTransactionId"] for r in rows if r.get("relatedTransactionId")})


def fetch_live_pending(league, team_id: int, transaction_period: int | None, with_retired: bool = False):
    """Queue view + transaction log for the transaction period and the one before it."""
    pending_body = _raw(league, "mPendingTransactions")
    periods = sorted({p for p in (transaction_period, (transaction_period or 0) - 1, league.scoringPeriodId)
                      if p and p >= 1})
    flt = json.dumps({"transactions": {"filterType": {"value": list(QUEUE_TYPES)}}})
    logs = []
    for sp in periods:
        try:
            logs.append(league.espn_request.league_get(params={"view": "mTransactions2", "scoringPeriodId": sp},
                                                       headers={"x-fantasy-filter": flt}))
        except Exception:
            continue
    rows = unretired_pending(pending_body, logs, team_id)
    return (rows, retired_ids(pending_body, logs)) if with_retired else rows


def pending_transactions(league, team_id: int, raw_txs: list | None = None) -> list:
    """My live pending moves, with names resolved even for free agents."""
    out = []
    if raw_txs is None:
        try:
            raw_txs = fetch_live_pending(league, team_id, league.scoringPeriodId)
        except Exception as exc:
            return [{"type": "NOTICE", "status": "ERROR", "process_date": "", "partner": "",
                     "incoming": [], "outgoing": [], "note": f"Could not read pending moves: {exc}"}]

    name_map = {p.playerId: f"{p.name} ({p.position} - {p.proTeam})" for t in league.teams for p in t.roster}
    unknown = {it.get("playerId") for tx in raw_txs for it in tx.get("items", []) or []
               if it.get("playerId") and it.get("playerId") not in name_map}
    if unknown:
        try:
            found = league.player_info(playerId=list(unknown))
            for p in (found if isinstance(found, list) else [found]):
                if p:
                    name_map[p.playerId] = f"{p.name} ({p.position} - {p.proTeam})"
        except Exception:
            pass
    team_names = {t.team_id: t.team_name for t in league.teams}

    for tx in raw_txs:
        items = tx.get("items", []) or []
        involved = tx.get("teamId") == team_id or any(
            it.get("fromTeamId") == team_id or it.get("toTeamId") == team_id for it in items)
        if not involved:
            continue
        exec_ms = tx.get("executionDate") or tx.get("proposedDate")
        incoming, outgoing, partner = [], [], None
        for it in items:
            desc = name_map.get(it.get("playerId"), f"Player {it.get('playerId')}")
            if it.get("toTeamId") == team_id:
                incoming.append(desc)
                partner = partner or it.get("fromTeamId")
            elif it.get("fromTeamId") == team_id:
                outgoing.append(desc)
                partner = partner or it.get("toTeamId")
        partner_name = team_names.get(partner) if partner not in (None, 0, -1) else "Waivers / Free Agency"
        out.append({
            "id": tx.get("id"),
            "type": tx.get("type", "TRANSACTION"),
            "status": tx.get("status", "PENDING"),
            "process_date": datetime.fromtimestamp(exec_ms / 1000).strftime("%a %b %d, %I:%M %p") if exec_ms else "TBD",
            "partner": partner_name or f"Team {partner}",
            "incoming": incoming,
            "outgoing": outgoing,
            "bid": tx.get("bidAmount"),
        })
    return out


def free_agents(league, week: int, per_position: int = 75) -> list:
    """FA + waiver pool per position with real % owned and % change from ESPN."""
    schedule = _pro_schedule(league, week)
    seen, pool = set(), []
    for pos, slot in FA_POSITION_SLOTS.items():
        filters = {"players": {
            "filterStatus": {"value": ["FREEAGENT", "WAIVERS"]},
            "filterSlotIds": {"value": [slot]},
            "limit": per_position,
            "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
            "sortDraftRanks": {"sortPriority": 100, "sortAsc": True, "value": "STANDARD"},
        }}
        try:
            data = league.espn_request.league_get(
                params={"view": "kona_player_info", "scoringPeriodId": week},
                headers={"x-fantasy-filter": json.dumps(filters)},
            )
        except Exception:
            continue
        for entry in data.get("players", []) or []:
            pl = entry.get("player", {}) or {}
            pid = pl.get("id")
            if pid in seen:
                continue
            seen.add(pid)
            own = pl.get("ownership", {}) or {}
            pro_id = pl.get("proTeamId", 0)
            sched = schedule.get(pro_id)
            pool.append({
                "player_id": pid,
                "name": pl.get("fullName", ""),
                "pos": pos,
                "pro_team": PRO_TEAM_MAP.get(pro_id, "FA"),
                "opponent": _opp_label(sched),
                "kickoff": _kickoff(sched),
                "kickoff_ms": sched[1] if sched else None,
                "opp_id": sched[0] if sched else None,
                "projected": _projection_from_raw(pl, week),
                "pct_owned": round(float(own.get("percentOwned", 0) or 0), 1),
                # ESPN field; None when the payload omits it so the UI can say "n/a"
                "pct_change": (round(float(own["percentChange"]), 2)
                               if own.get("percentChange") is not None else None),
                "status": _status_code(pl.get("injuryStatus")),
                "on_waivers": entry.get("status") == "WAIVERS",
            })
    return pool


def compute_alerts(snap: dict) -> list:
    alerts = []
    starters = [p for p in snap["roster"] if p["slot_id"] not in NON_STARTING_SLOTS]
    for p in starters:
        if p["on_bye"]:
            alerts.append({"level": "critical", "text": f"{p['name']} ({p['slot']}) is on BYE but starting."})
        elif p["status"] in UNSTARTABLE:
            alerts.append({"level": "critical", "text": f"{p['name']} ({p['slot']}) is {p['status_raw']} but starting."})
        elif p["status"] in {"Q", "D"}:
            alerts.append({"level": "warning", "text": f"{p['name']} ({p['slot']}) is {p['status_raw']} — have a pivot ready."})
    for p in snap["roster"]:
        if p["slot_id"] == IR_SLOT and p["status"] not in {"IR", "O", "SSPD"}:
            alerts.append({"level": "critical",
                           "text": f"{p['name']} sits in IR but is {p['status_raw']}. ESPN locks adds/drops until moved."})
    filled = {}
    for p in starters:
        filled[p["slot_id"]] = filled.get(p["slot_id"], 0) + 1
    for slot_id, cap in snap.get("slot_counts", {}).items():
        open_n = cap - filled.get(int(slot_id), 0)
        if open_n > 0:
            alerts.append({"level": "critical", "text": f"{open_n} open {SLOT_NAMES.get(int(slot_id), slot_id)} slot(s)."})
    return alerts


def discover_my_teams(settings: Settings, candidates: list[dict]) -> list[dict]:
    """Confirm history candidates against ESPN and return the team this SWID owns in each league."""
    s2, swid = sanitize_cookies(settings.espn_s2, settings.swid)
    if not (s2 and swid):
        return [{"league_id": c["league_id"], "error": "ESPN_S2 / ESPN_SWID not set"} for c in candidates]
    results = []
    this_year = datetime.now().year
    for c in candidates:
        seasons = list(dict.fromkeys([this_year, int(c["season"]) if c.get("season") else this_year]))
        for season in seasons:
            try:
                league = League(league_id=int(c["league_id"]), year=season, espn_s2=s2, swid=swid)
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                continue
            mine = [t for t in league.teams
                    if swid.lower() in {(o.get("id", "") if isinstance(o, dict) else str(o)).lower()
                                        for o in (t.owners or [])}]
            if mine:
                t = mine[0]
                results.append({"league_id": c["league_id"], "season": season,
                                "league_name": getattr(league.settings, "name", ""),
                                "team_id": t.team_id, "team_name": t.team_name,
                                "history_team_id": c.get("team_id")})
            else:
                results.append({"league_id": c["league_id"], "season": season,
                                "error": "Connected, but no team in this league lists your SWID as owner."})
            break
        else:
            results.append({"league_id": c["league_id"], "error": last_err})
    return results
