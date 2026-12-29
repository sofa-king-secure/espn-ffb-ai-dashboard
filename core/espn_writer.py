"""
ESPN lineup writes (start/sit only -- no adds, drops, waivers, or trades).

ESPN has no public write API, and espn-api is read-only. The write surface
below comes from community reverse-engineering, confirmed end-to-end against a
live 2026 league (jwulff/fantasy-sports PR #92, 2026-09-12) and matching the
shape used by ryanjadhav/espn-fantasy:

  POST https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}
       /segments/0/leagues/{league}/transactions/
  body: {"type": "ROSTER", "executionType": "EXECUTE", "teamId": ..,
         "scoringPeriodId": <current>, "items": [{"type": "LINEUP", ...}]}

Behavior this module is built around:
  * One POST with every changed slot is atomic -- all or nothing.
  * Items must only contain changed slots (from == to -> TRAN_ROSTER_SAME_SLOT).
  * Locked players -> 409 TRAN_LINEUP_LOCKED (we pre-check lineupLocked).
  * Only the current scoring period is writable.
  * There is NO server-side dry run, so "preview" is client-side only.
  * The session cookie may be able to write teams you don't own (commissioner),
    so ownership is enforced client-side before anything is sent.
  * Unofficial API: ESPN can change or block it at any time.
"""
from __future__ import annotations

import time

import requests

from .auth import sanitize_cookies
from .config import Settings
from .espn_client import BROWSER_HEADERS, SLOT_NAMES

WRITE_URL = ("https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
             "/segments/0/leagues/{league}/transactions/")
READ_URL = ("https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
            "/segments/0/leagues/{league}")


def _cookies(settings: Settings) -> dict:
    s2, swid = sanitize_cookies(settings.espn_s2, settings.swid)
    return {"espn_s2": s2, "SWID": swid}


def build_payload(snapshot: dict, moves: list[dict], settings: Settings) -> dict:
    team_id = int(snapshot["meta"]["team_id"])
    _, swid = sanitize_cookies("", settings.swid)
    return {
        "isLeagueManager": False,
        "teamId": team_id,
        "type": "ROSTER",
        "memberId": swid,
        "scoringPeriodId": int(snapshot["meta"]["scoring_period"]),
        "executionType": "EXECUTE",
        "items": [{
            "playerId": m["player_id"],
            "type": "LINEUP",
            "fromLineupSlotId": m["from_slot_id"],
            "toLineupSlotId": m["to_slot_id"],
            "fromTeamId": team_id,
            "toTeamId": team_id,
        } for m in moves],
    }


def preflight(snapshot: dict, moves: list[dict], settings: Settings, max_age_min: int = 20) -> list[str]:
    """Reasons NOT to send. Empty list = clear to submit."""
    problems = []
    if not snapshot["meta"].get("writable", True):
        problems.append(f"This is an upcoming Week {snapshot['meta']['week']} snapshot. ESPN only accepts lineup "
                        "changes for the current week; switch to This week and run a live refresh to apply.")
    if not settings.enable_lineup_writes:
        problems.append("ENABLE_LINEUP_WRITES is false (Configuration tab).")
    if not moves:
        problems.append("No lineup changes to send.")
    if str(snapshot["meta"]["team_id"]) != str(settings.team_id):
        problems.append("Snapshot team does not match ESPN_TEAM_ID.")
    if not snapshot.get("swid_owns_team"):
        problems.append("Your SWID is not listed as an owner of this team. Refusing cross-team write.")
    locked = {p["player_id"] for p in snapshot["roster"] if p["locked"]}
    for m in moves:
        if m["player_id"] in locked:
            problems.append(f"{m['name']} is locked.")
        if m["from_slot_id"] == m["to_slot_id"]:
            problems.append(f"{m['name']}: no-op move would be rejected.")
    try:
        from datetime import datetime
        age = (datetime.now() - datetime.fromisoformat(snapshot["meta"]["fetched_at"])).total_seconds() / 60
        if age > max_age_min:
            problems.append(f"Snapshot is {age:.0f} min old. Run a live refresh first so slot ids and locks are current.")
    except Exception:
        problems.append("Snapshot timestamp unreadable; refresh first.")
    return problems


def _parse_error(resp) -> tuple[str, str]:
    try:
        body = resp.json()
    except ValueError:
        return "HTTP_%d" % resp.status_code, resp.text[:300]
    kinds, msgs = [], []

    def walk(obj):
        if isinstance(obj, dict):
            if isinstance(obj.get("type"), str) and obj["type"].isupper():
                kinds.append(obj["type"])
            if isinstance(obj.get("message"), str):
                msgs.append(obj["message"])
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)
    walk(body)
    return (kinds[0] if kinds else f"HTTP_{resp.status_code}"), ("; ".join(dict.fromkeys(msgs)) or str(body)[:300])


def submit(snapshot: dict, moves: list[dict], settings: Settings) -> dict:
    problems = preflight(snapshot, moves, settings)
    if problems:
        return {"ok": False, "stage": "preflight", "problems": problems}

    payload = build_payload(snapshot, moves, settings)
    url = WRITE_URL.format(season=settings.season, league=settings.league_id)
    headers = dict(BROWSER_HEADERS)
    headers.update({"Content-Type": "application/json",
                    "X-Fantasy-Source": "kona", "X-Fantasy-Platform": "espn-fantasy-web"})
    started = time.time()
    try:
        resp = requests.post(url, json=payload, headers=headers, cookies=_cookies(settings), timeout=30)
    except requests.Timeout:
        # Never blind-retry a write: read back first.
        verdict = verify(snapshot, moves, settings)
        return {"ok": verdict["match"], "stage": "timeout", "payload": payload, "verify": verdict,
                "message": "Request timed out; state was read back instead of retrying."}
    except requests.RequestException as exc:
        return {"ok": False, "stage": "network", "payload": payload, "message": str(exc)}

    result = {"stage": "response", "http": resp.status_code, "payload": payload,
              "elapsed_ms": int((time.time() - started) * 1000)}
    if resp.status_code == 200:
        try:
            result["espn_status"] = resp.json().get("status")
        except ValueError:
            result["espn_status"] = None
        result["verify"] = verify(snapshot, moves, settings)
        result["ok"] = result["verify"]["match"]
        result["message"] = ("Lineup updated and confirmed by read-back." if result["ok"]
                             else "ESPN accepted the request but the read-back differs. Check ESPN directly.")
        return result

    kind, msg = _parse_error(resp)
    result.update(ok=False, error_type=kind, message=_explain(resp.status_code, kind, msg))
    return result


def _explain(code: int, kind: str, msg: str) -> str:
    hints = {
        "TRAN_LINEUP_LOCKED": "A player in this change has already kicked off. Nothing was applied.",
        "TRAN_ROSTER_SAME_SLOT": "A move targeted the slot the player is already in. Nothing was applied.",
        "TRAN_INVALID_SCORINGPERIOD_NOT_CURRENT": "Only the current scoring period can be edited. Refresh and retry.",
        "AUTH_MISSING_CREDENTIALS": "ESPN rejected the cookies on the write host.",
        "TRAN_ROSTER_LIMIT_EXCEEDED_ONE": "Your roster is full. Add a drop to this move.",
        "TRAN_ROSTER_SLOT_LIMIT_EXCEEDED": "That would exceed a roster slot limit.",
        "TRAN_PLAYER_NOT_ON_TEAM": "The player to drop is no longer on your team.",
        "TRAN_PLAYER_NOT_FREEAGENT": "That player is on waivers: submit a waiver claim instead of an instant add.",
        "TRAN_PLAYER_NOT_AVAILABLE": "That player is on another team's roster.",
        "TRAN_ACQUISITION_BUDGET_NOT_SUPPORTED": "This league doesn't use FAAB; send the claim without a bid.",
        "TRAN_INVALID_ITEM_TYPE_COUNT": "ESPN allows exactly one add per transaction.",
    }
    if code == 401 and kind not in hints:
        return (f"401 from the write host ({msg}). Reads worked with the same cookie, so this is not "
                "proof of expiry; re-sync cookies from Firefox and retry once.")
    return f"{code} {kind}: {hints.get(kind, msg)}"


def verify(snapshot: dict, moves: list[dict], settings: Settings) -> dict:
    """Read the roster back and confirm every requested slot landed."""
    url = READ_URL.format(season=settings.season, league=settings.league_id)
    try:
        r = requests.get(url, params={"view": "mRoster", "scoringPeriodId": snapshot["meta"]["scoring_period"]},
                         headers=BROWSER_HEADERS, cookies=_cookies(settings), timeout=30)
        r.raise_for_status()
        team_id = int(snapshot["meta"]["team_id"])
        entries = next((t.get("roster", {}).get("entries", []) for t in r.json().get("teams", [])
                        if t.get("id") == team_id), [])
        now = {e.get("playerId"): e.get("lineupSlotId") for e in entries}
    except Exception as exc:
        return {"match": False, "error": f"Read-back failed: {exc}", "details": []}
    details = [{"name": m["name"], "wanted": SLOT_NAMES.get(m["to_slot_id"], m["to_slot_id"]),
                "actual": SLOT_NAMES.get(now.get(m["player_id"]), now.get(m["player_id"])),
                "ok": now.get(m["player_id"]) == m["to_slot_id"]} for m in moves]
    return {"match": all(d["ok"] for d in details), "details": details}


# ===================================================================== roster transactions
"""Waiver claims, free-agent add/drops, standalone drops, and claim cancels.

Shapes captured live by jwulff/fantasy-sports (#108/#121) and matching ryanjadhav/espn-fantasy:
  claim      type WAIVER,    items ADD(toTeamId) [+ DROP(fromTeamId)], bidAmount only in FAAB leagues
             -> 200 status PENDING; nothing changes until waivers process
  free agent type FREEAGENT, exactly one ADD [+ DROP]                  -> 200 EXECUTED
  drop only  type ROSTER,    DROP(fromTeamId)                           -> 200 EXECUTED
  cancel     type WAIVER, executionType CANCEL, relatedTransactionId, no items -> 200 CANCELED
Drops are effectively irreversible (the player goes to waivers), so every send is one explicit approval,
re-reads the live pending queue first, and refuses anything touching a player already in a pending move.
"""

ROSTER_KINDS = {"claim": "WAIVER", "free_agent": "FREEAGENT", "drop": "ROSTER"}
TXN_HEADERS = {"Content-Type": "application/json", "X-Fantasy-Source": "kona", "X-Fantasy-Platform": "espn-fantasy-web"}


def _envelope(snapshot: dict, settings: Settings, kind: str) -> dict:
    team_id = int(snapshot["meta"]["team_id"])
    _, swid = sanitize_cookies("", settings.swid)
    return {"isLeagueManager": False, "teamId": team_id, "type": kind, "memberId": swid,
            "scoringPeriodId": int(snapshot["meta"]["scoring_period"]), "executionType": "EXECUTE"}


def build_roster_payload(snapshot: dict, action: dict, settings: Settings) -> dict:
    team_id = int(snapshot["meta"]["team_id"])
    body = _envelope(snapshot, settings, ROSTER_KINDS[action["kind"]])
    items = []
    if action.get("add"):
        items.append({"playerId": int(action["add"]["player_id"]), "type": "ADD", "toTeamId": team_id})
    if action.get("drop"):
        items.append({"playerId": int(action["drop"]["player_id"]), "type": "DROP", "fromTeamId": team_id})
    body["items"] = items
    if action["kind"] == "claim" and action.get("bid") is not None and (snapshot.get("faab") or {}).get("using"):
        body["bidAmount"] = int(action["bid"])
    return body


def _get(settings: Settings, params: dict, filt: dict | None = None) -> dict:
    headers = dict(BROWSER_HEADERS)
    if filt is not None:
        import json as _json
        headers["x-fantasy-filter"] = _json.dumps(filt)
    r = requests.get(READ_URL.format(season=settings.season, league=settings.league_id), params=params,
                     headers=headers, cookies=_cookies(settings), timeout=30)
    r.raise_for_status()
    return r.json()


def live_pending_now(snapshot: dict, settings: Settings) -> list[dict]:
    """Re-read the queue + transaction log right before a write (the snapshot may be minutes old)."""
    from .espn_client import QUEUE_TYPES, unretired_pending
    team_id = int(snapshot["meta"]["team_id"])
    sp = int(snapshot["meta"]["scoring_period"])
    pending = _get(settings, {"view": "mPendingTransactions"})
    logs = []
    for period in sorted({sp, sp - 1} - {0}):
        logs.append(_get(settings, {"view": "mTransactions2", "scoringPeriodId": period},
                         {"transactions": {"filterType": {"value": list(QUEUE_TYPES)}}}))
    return unretired_pending(pending, logs, team_id)


def players_in(rows: list[dict]) -> set:
    return {it.get("playerId") for r in rows for it in (r.get("items") or []) if it.get("playerId") is not None}


def roster_preflight(snapshot: dict, action: dict, settings: Settings, live_rows: list[dict] | None,
                     outstanding_ids: set, max_age_min: int = 20) -> list[str]:
    """Reasons NOT to send a roster move. Empty list = clear."""
    problems = []
    meta = snapshot["meta"]
    if not settings.enable_roster_writes:
        problems.append("ENABLE_ROSTER_WRITES is false (Configuration tab).")
    if not meta.get("writable", True):
        problems.append("This is an upcoming-week snapshot; switch to This week and refresh.")
    if str(meta["team_id"]) != str(settings.team_id):
        problems.append("Snapshot team does not match ESPN_TEAM_ID.")
    if not snapshot.get("swid_owns_team"):
        problems.append("Your SWID is not listed as an owner of this team. Refusing cross-team write.")
    try:
        from datetime import datetime
        age = (datetime.now() - datetime.fromisoformat(meta["fetched_at"])).total_seconds() / 60
        if age > max_age_min:
            problems.append(f"Data is {age:.0f} min old. Refresh from ESPN first.")
    except Exception:
        problems.append("Snapshot timestamp unreadable; refresh first.")
    if action["kind"] not in ROSTER_KINDS:
        problems.append(f"Unknown action type {action['kind']!r}.")
        return problems
    add, drop = action.get("add"), action.get("drop")
    if action["kind"] in ("claim", "free_agent") and not add:
        problems.append("A claim or free-agent move needs a player to add.")
    if action["kind"] == "drop" and (add or not drop):
        problems.append("A drop-only move needs exactly one player to drop and no add.")
    roster = {p["player_id"]: p for p in snapshot.get("roster", [])}
    if drop:
        rp = roster.get(drop["player_id"])
        if rp is None:
            problems.append(f"{drop['name']} is not on your roster.")
        elif rp.get("locked"):
            problems.append(f"{drop['name']}'s game has started: refusing to drop a locked player.")
    if add:
        fa = {f["player_id"]: f for f in snapshot.get("free_agents", [])}.get(add["player_id"])
        if add["player_id"] in roster:
            problems.append(f"{add['name']} is already on your roster.")
        elif fa is None:
            problems.append(f"{add['name']} is not in the free-agent/waiver pool from this refresh.")
        elif fa.get("on_waivers") and action["kind"] == "free_agent":
            problems.append(f"{add['name']} is on waivers: this has to be a waiver claim.")
        elif not fa.get("on_waivers") and action["kind"] == "claim":
            problems.append(f"{add['name']} is a free agent: use an instant add, not a claim.")
    if live_rows is None:
        problems.append("Couldn't read your pending moves from ESPN, so a duplicate can't be ruled out. Retry.")
    else:
        busy = players_in(live_rows) | outstanding_ids
        for who in (add, drop):
            if who and who["player_id"] in busy:
                problems.append(f"{who['name']} is already in a pending move. Wait for it to process or cancel it.")
    return problems


def _post_txn(payload: dict, settings: Settings):
    url = WRITE_URL.format(season=settings.season, league=settings.league_id)
    headers = dict(BROWSER_HEADERS)
    headers.update(TXN_HEADERS)
    return requests.post(url, json=payload, headers=headers, cookies=_cookies(settings), timeout=30)


def _txn_rows(resp) -> list[dict]:
    try:
        body = resp.json()
    except ValueError:
        return []
    rows = body.get("transactions") if isinstance(body, dict) else None
    return [r for r in (rows if isinstance(rows, list) else [body]) if isinstance(r, dict)]


def _my_roster_ids(snapshot: dict, settings: Settings) -> set:
    data = _get(settings, {"view": "mRoster", "scoringPeriodId": snapshot["meta"]["scoring_period"]})
    team_id = int(snapshot["meta"]["team_id"])
    entries = next((t.get("roster", {}).get("entries", []) for t in data.get("teams", []) if t.get("id") == team_id), [])
    return {e.get("playerId") for e in entries}


def submit_roster(snapshot: dict, action: dict, settings: Settings, outstanding_ids: set) -> dict:
    """Send one roster move after a live pending re-check; read back the result."""
    try:
        live = live_pending_now(snapshot, settings)
    except Exception as exc:
        live = None
        live_err = str(exc)
    problems = roster_preflight(snapshot, action, settings, live, outstanding_ids)
    if problems:
        return {"ok": False, "stage": "preflight", "problems": problems,
                "message": "; ".join(problems) + (f" ({live_err})" if live is None else "")}
    payload = build_roster_payload(snapshot, action, settings)
    try:
        resp = _post_txn(payload, settings)
    except requests.Timeout:
        # never resend blind: report and let the next refresh show what landed
        return {"ok": False, "stage": "timeout", "payload": payload, "espn_status": "UNKNOWN",
                "message": "ESPN didn't answer in time. Don't resend: refresh and check Pending moves first."}
    except requests.RequestException as exc:
        return {"ok": False, "stage": "network", "payload": payload, "message": str(exc)}
    if resp.status_code != 200:
        kind, msg = _parse_error(resp)
        return {"ok": False, "stage": "response", "http": resp.status_code, "payload": payload,
                "error_type": kind, "message": _explain(resp.status_code, kind, msg)}
    rows = _txn_rows(resp)
    row = rows[0] if rows else {}
    status, espn_id = str(row.get("status") or ""), row.get("id")
    result = {"stage": "response", "http": 200, "payload": payload, "espn_status": status, "espn_id": espn_id}
    try:
        if action["kind"] == "claim":
            queued = espn_id in {r.get("id") for r in live_pending_now(snapshot, settings)}
            result["ok"] = status == "PENDING"
            result["message"] = ("Claim submitted; ESPN shows it pending until waivers process." if queued else
                                 "Claim accepted (PENDING). ESPN's queue view didn't list it yet; private leagues "
                                 "sometimes omit it. It's tracked here and blocks duplicates.")
        else:
            ids = _my_roster_ids(snapshot, settings)
            landed = (not action.get("add") or action["add"]["player_id"] in ids) and                      (not action.get("drop") or action["drop"]["player_id"] not in ids)
            result["ok"] = landed
            result["message"] = ("Done and confirmed by read-back." if landed else
                                 f"ESPN answered {status or '200'} but the roster read-back doesn't match. Check ESPN.")
    except Exception as exc:
        result["ok"] = status in ("PENDING", "EXECUTED")
        result["message"] = f"ESPN answered {status}; read-back failed ({exc}). Refresh to confirm."
    return result


def cancel_claim(snapshot: dict, espn_id: str, settings: Settings) -> dict:
    if not settings.enable_roster_writes:
        return {"ok": False, "message": "ENABLE_ROSTER_WRITES is false (Configuration tab)."}
    if not snapshot.get("swid_owns_team"):
        return {"ok": False, "message": "Your SWID is not listed as an owner of this team."}
    payload = _envelope(snapshot, settings, "WAIVER")
    payload.update(executionType="CANCEL", relatedTransactionId=str(espn_id))
    try:
        resp = _post_txn(payload, settings)
    except requests.RequestException as exc:
        return {"ok": False, "payload": payload, "message": f"Network error: {exc}. Refresh before retrying."}
    if resp.status_code != 200:
        kind, msg = _parse_error(resp)
        return {"ok": False, "payload": payload, "message": _explain(resp.status_code, kind, msg)}
    rows = _txn_rows(resp)
    status = str((rows[0] if rows else {}).get("status") or "")
    return {"ok": status in ("CANCELED", "CANCELLED", ""), "payload": payload,
            "message": "Claim cancelled." if status.startswith("CANCEL") else f"ESPN answered {status or '200'}."}
