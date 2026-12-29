"""
Action queue: AI-proposed roster moves, a persistent log of what was sent, and reconciliation
against ESPN so nothing is submitted twice.

States in the log
  pending     ESPN shows the move queued (waiver claim waiting to process)
  done        executed and confirmed (instant add/drop, or a claim that processed onto the roster)
  failed      ESPN rejected it, or a claim processed without the player landing (outbid / lower priority)
  cancelled   withdrawn from the dashboard
  unverified  sent, but ESPN neither lists it nor shows the result yet (timeout, or a private league
              omitting its queue). Blocks the same players until ESPN settles it or you clear it.
Anything pending or unverified keeps its players off-limits for new moves.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path

from .config import data_dir

BLOCKING = ("pending", "unverified")


def _path(league_id, team_id) -> Path:
    d = data_dir() / "actions"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"actions-{league_id}-{team_id}.json"


def load_log(league_id, team_id) -> list[dict]:
    p = _path(league_id, team_id)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def save_log(league_id, team_id, log: list[dict]) -> None:
    _path(league_id, team_id).write_text(json.dumps(log[-300:], indent=1), encoding="utf-8")


def describe(action: dict) -> str:
    add, drop = action.get("add"), action.get("drop")
    def tag(p):
        bits = ", ".join(x for x in (p.get("pos"), p.get("pro_team")) if x)
        return f"{p['name']} ({bits})" if bits else p["name"]
    a = tag(add) if add else ""
    d = tag(drop) if drop else ""
    if action["kind"] == "claim":
        bid = f" with a ${action['bid']} bid" if action.get("bid") is not None else ""
        return f"Waiver claim: add {a}" + (f", drop {d}" if d else "") + bid
    if action["kind"] == "free_agent":
        return f"Free-agent add: {a}" + (f", drop {d}" if d else "")
    return f"Drop {d}"


def outstanding_ids(log: list[dict]) -> set:
    ids = set()
    for e in log:
        if e.get("state") in BLOCKING:
            for who in (e.get("add"), e.get("drop")):
                if who:
                    ids.add(who["player_id"])
    return ids


def record(league_id, team_id, snapshot: dict, action: dict, result: dict) -> dict:
    if result.get("ok"):
        state = "pending" if action["kind"] == "claim" else "done"
    elif result.get("stage") == "preflight":
        return {}  # nothing was sent; don't log it
    elif result.get("stage") in ("timeout", "network") or result.get("espn_status") == "UNKNOWN":
        state = "unverified"
    elif result.get("http") == 200:
        state = "unverified"  # ESPN said yes but the read-back disagreed
    else:
        state = "failed"
    entry = {"id": uuid.uuid4().hex[:10], "at": datetime.now().isoformat(timespec="seconds"),
             "week": snapshot["meta"]["week"], "kind": action["kind"], "add": action.get("add"),
             "drop": action.get("drop"), "bid": action.get("bid"), "reason": action.get("reason", ""),
             "source": action.get("source", ""), "espn_id": result.get("espn_id"),
             "espn_status": result.get("espn_status"), "state": state, "message": result.get("message", "")}
    log = load_log(league_id, team_id)
    log.append(entry)
    save_log(league_id, team_id, log)
    return entry


def set_state(league_id, team_id, entry_id: str, state: str, note: str = "") -> None:
    log = load_log(league_id, team_id)
    for e in log:
        if e["id"] == entry_id:
            e["state"] = state
            if note:
                e["message"] = note
            e["resolved_at"] = datetime.now().isoformat(timespec="seconds")
    save_log(league_id, team_id, log)


def reconcile(league_id, team_id, snapshot: dict) -> list[str]:
    """Settle pending/unverified entries against a fresh snapshot. Returns plain-language changes."""
    if snapshot.get("pending_error") or snapshot["meta"].get("mode") == "next":
        return []
    log = load_log(league_id, team_id)
    live_ids = {r.get("id") for r in snapshot.get("pending_raw", [])}
    live_players = {it.get("playerId") for r in snapshot.get("pending_raw", []) for it in (r.get("items") or [])}
    retired = set(snapshot.get("pending_retired") or [])
    roster = {p["player_id"] for p in snapshot.get("roster", [])}
    notes = []
    for e in log:
        if e.get("state") not in BLOCKING:
            continue
        add, drop = e.get("add"), e.get("drop")
        if e.get("espn_id") and e["espn_id"] in live_ids:
            if e["state"] != "pending":
                e["state"] = "pending"
                notes.append(f"{describe(e)}: now listed as pending on ESPN.")
            continue
        added = bool(add) and add["player_id"] in roster
        dropped = bool(drop) and drop["player_id"] not in roster
        if added or (not add and dropped):
            e["state"], e["resolved_at"] = "done", datetime.now().isoformat(timespec="seconds")
            notes.append(f"{describe(e)}: processed — done.")
        elif e.get("espn_id") and e["espn_id"] in retired:
            # ESPN's log has a PROCESS/CANCEL row for it and the player isn't on the roster
            e["state"], e["resolved_at"] = "failed", datetime.now().isoformat(timespec="seconds")
            e["message"] = "Claim processed or cancelled on ESPN without the player landing (outbid, lower priority)."
            notes.append(f"{describe(e)}: didn't go through.")
        elif e["state"] == "pending" and not ({p["player_id"] for p in (add, drop) if p} & live_players):
            # gone from the queue but ESPN hasn't logged how it ended: keep blocking, flag it
            e["state"] = "unverified"
            e["message"] = "No longer listed as pending and no result logged yet. Still blocking these players."
            notes.append(f"{describe(e)}: no longer listed, result not logged yet — still blocked.")
        # an unverified entry ESPN still doesn't settle stays blocking until cleared by hand
    save_log(league_id, team_id, log)
    return notes


def validate_proposals(snapshot: dict, proposals: list[dict], blocked_ids: set) -> list[dict]:
    """Turn the AI's {add_player_id, drop_player_id, bid, reason} into checked actions."""
    roster = {p["player_id"]: p for p in snapshot.get("roster", [])}
    pool = {f["player_id"]: f for f in snapshot.get("free_agents", [])}
    out, used = [], set()

    def who(p):
        return {"player_id": p["player_id"], "name": p["name"], "pos": p.get("pos", ""), "pro_team": p.get("pro_team", "")}

    for raw in proposals[:5]:
        notes = []
        add_id, drop_id = raw.get("add_player_id"), raw.get("drop_player_id")
        add = pool.get(int(add_id)) if isinstance(add_id, (int, str)) and str(add_id).lstrip("-").isdigit() else None
        drop = roster.get(int(drop_id)) if isinstance(drop_id, (int, str)) and str(drop_id).lstrip("-").isdigit() else None
        if add_id not in (None, "") and add is None:
            notes.append(f"AI named add id {add_id}, which isn't in the free-agent/waiver pool. Skipped.")
        if drop_id not in (None, "") and drop is None:
            notes.append(f"AI named drop id {drop_id}, which isn't on your roster. Skipped.")
        if notes or (add is None and drop is None):
            out.append({"invalid": True, "reason": raw.get("reason", ""), "problems": notes or ["Empty move."]})
            continue
        kind = ("claim" if add.get("on_waivers") else "free_agent") if add else "drop"
        problems = []
        for p in (add, drop):
            if p and (p["player_id"] in used or p["player_id"] in blocked_ids):
                problems.append(f"{p['name']} is already in a pending or proposed move.")
        if drop and drop.get("locked"):
            problems.append(f"{drop['name']}'s game has started; can't drop a locked player.")
        for p in (add, drop):
            if p:
                used.add(p["player_id"])
        bid = raw.get("bid") if (snapshot.get("faab") or {}).get("using") and kind == "claim" else None
        out.append({"kind": kind, "add": who(add) if add else None, "drop": who(drop) if drop else None,
                    "bid": int(bid) if isinstance(bid, (int, float)) else None, "reason": raw.get("reason", ""),
                    "source": "AI", "problems": problems,
                    "proj_add": add.get("projected") if add else None, "proj_drop": drop.get("projected") if drop else None})
    return out
