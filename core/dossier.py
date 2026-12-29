"""Markdown dossier built from a snapshot. Feeds the AI, the .md export, and the Word export."""
from __future__ import annotations

from .espn_client import SLOT_NAMES, NON_STARTING_SLOTS, IR_SLOT


def _row(cells):
    return "| " + " | ".join(str(c) for c in cells) + " |"


def spread_text(spread: float) -> str:
    if spread > 0:
        return f"Favored by {spread:.2f}"
    if spread < 0:
        return f"Underdog by {abs(spread):.2f}"
    return "Pick'em"


def build_markdown(snap: dict, fa_limit: int = 10) -> str:
    m, mu = snap["meta"], snap["matchup"]
    out = [
        f"# ESPN Fantasy Dossier | Week {m['week']}",
        f"**Team:** {m['team_name']} | **Record:** {m['record']} | **Standing:** {m.get('standing')}",
        f"*Snapshot: {m['fetched_at']} | Scoring period {m['scoring_period']} | Opp: '@DET' = away at DET, 'DET' = home vs DET; kickoff times in UTC*",
        ("**UPCOMING WEEK (analysis only):** the lineup shown is my current lineup carried forward; live scores "
         "are zero. Plan start/sit and waiver moves for this week." if m.get("mode") == "next" else ""), "",
        "## 1. Pending Moves & Trade Pipeline",
    ]
    if snap["pending"]:
        for pm in snap["pending"]:
            out.append(f"- **{pm['type']}** ({pm['status']}) processing {pm['process_date']} with {pm['partner']}")
            if pm.get("incoming"):
                out.append(f"  - Incoming: {', '.join(pm['incoming'])}")
            if pm.get("outgoing"):
                out.append(f"  - Outgoing: {', '.join(pm['outgoing'])}")
    else:
        out.append("- No pending trades or waiver claims.")
    if snap.get("pending_error"):
        out.append(f"- WARNING: ESPN's pending queue couldn't be read ({snap['pending_error']}); assume moves may be pending.")
    for line in snap.get("actions_outstanding") or []:
        out.append(f"- Sent from the dashboard, not yet settled by ESPN (treat as pending, don't re-propose): {line}")

    out += ["", f"## 2. Matchup (Week {m['week']})",
            f"- Opponent: {mu['opponent']}",
            f"- Projected: {m['team_name']} {mu['my_projected']} vs {mu['opp_projected']}",
            f"- Live score: {mu['my_score']} - {mu['opp_score']}",
            f"- Spread: {spread_text(mu['spread'])}", ""]

    header = ["Slot", "Player", "Pos", "Team", "Opp", "Kickoff", "Status", "Proj", "Actual", "Locked"]
    starters = [p for p in snap["roster"] if p["slot_id"] not in NON_STARTING_SLOTS]
    reserves = [p for p in snap["roster"] if p["slot_id"] in NON_STARTING_SLOTS]
    for title, group in (("## 3. Starting Lineup", starters), ("## 4. Bench & IR", reserves)):
        out += [title, _row(header), _row([":---"] * len(header))]
        for p in group:
            out.append(_row([p["slot"], p["name"], p["pos"], p["pro_team"], p["opponent"], p.get("kickoff", ""),
                             p["status"] or "OK", p["projected"], p["actual"], "yes" if p["locked"] else ""]))
        out.append("")

    out.append("## 5. Alerts")
    out += [f"- [{a['level'].upper()}] {a['text']}" for a in snap["alerts"]] or ["- None."]

    out += ["", "## 6. Waiver Wire — Top % Add Movers"]
    fa = [f for f in snap["free_agents"] if f.get("pct_change") is not None]
    fa.sort(key=lambda f: f["pct_change"], reverse=True)
    h = ["Player", "Pos", "Team", "Opp", "Kickoff", "Proj", "% Rost", "% Chg", "Status", "Next 4 opp rank (avg)"]
    out += [_row(h), _row([":---"] * len(h))]
    for f in fa[:fa_limit]:
        out.append(_row([f["name"], f["pos"], f["pro_team"], f["opponent"], f.get("kickoff", ""), f["projected"],
                         f"{f['pct_owned']}%", f"{f['pct_change']:+.2f}%", f["status"] or "OK",
                         _next4(snap, f["player_id"])]))
    for pos in ("QB", "RB", "WR", "TE", "D/ST", "K"):
        grp = sorted([f for f in snap["free_agents"] if f["pos"] == pos],
                     key=lambda f: (f.get("pct_change") or 0, f["projected"]), reverse=True)[:5]
        if grp:
            out.append(f"\n**{pos}:** " + "; ".join(
                f"{f['name']} ({f['pro_team']} {f['opponent']}{(' ' + f['kickoff']) if f.get('kickoff') else ''}, proj {f['projected']}, {f['pct_owned']}% rost"
                + (f", {f['pct_change']:+.1f}%" if f.get("pct_change") is not None else "") + ")" for f in grp))
    out += intel_markdown(snap.get("intel"), snap)
    out += confidence_markdown(snap.get("confidence"))
    out += schedule_markdown(snap)
    out += h2h_markdown(snap)
    return "\n".join(out)


def _next4(snap: dict, player_id) -> str:
    sa = ((snap.get("schedule_ahead") or {}).get("players") or {}).get(str(player_id)) or {}
    if not sa:
        return "-"
    games = " ".join(f"{g['opp']}({g['rank']})" if g["rank"] else g["opp"] for g in sa["games"])
    return f"{sa['avg_rank']} [{games}]" if sa.get("avg_rank") else games


def h2h_markdown(snap: dict) -> list[str]:
    h = (snap.get("confidence") or {}).get("head_to_head")
    if not h:
        return []
    out = ["", f"## 10. Head-to-head vs {h['opponent']} (statistical model)",
           f"Win probability {h['win_probability']:.0%}; model totals {h['my_total']} ± {h['my_sd']} vs "
           f"{h['opp_total']} ± {h['opp_sd']}; I'm favored in {h['slots_favored']} of {h['slots']} slots."
           + (" Some games have started; this is the pregame view." if h.get("games_started") else "")]
    hdr = ["Slot", "Mine", "My game", "Mean±SD", "P(I win slot)", "Theirs", "Their game", "Mean±SD"]
    out += [_row(hdr), _row([":---"] * len(hdr))]
    for r in h["rows"]:
        out.append(_row([r["slot"], r["mine"], r["mine_game"], f"{r['mine_mean']}±{r['mine_sd']}", f"{r['p_mine']:.0%}",
                         r["theirs"], r["theirs_game"], f"{r['theirs_mean']}±{r['theirs_sd']}"]))
    return out


def schedule_markdown(snap: dict) -> list[str]:
    sa = snap.get("schedule_ahead") or {}
    if not sa.get("players"):
        return []
    weeks = sa.get("weeks", [])
    out = ["", f"## 9. Schedule ahead (weeks {weeks[0]}-{weeks[-1]}) - ESPN opponent rank vs. each player's position",
           f"Rank 1 = that defense allows the FEWEST fantasy points to the position (toughest); 32 = the most (easiest). "
           f"Direction check against ESPN's points-allowed data: {sa.get('direction', 'unverified')}. "
           "Avg = mean rank over the games shown (higher = easier stretch)."]
    h = ["Player", "Pos", "Team"] + [f"Wk {w}" for w in weeks] + ["Avg rank"]
    out += [_row(h), _row([":---"] * len(h))]
    for p in snap["roster"]:
        row = (sa["players"].get(str(p["player_id"])) or {})
        games = row.get("games") or []
        out.append(_row([p["name"], p["pos"], p["pro_team"]]
                        + [f"{g['opp']} ({g['rank']})" if g.get("rank") else g.get("opp", "-") for g in games]
                        + [row.get("avg_rank") or "-"]))
    return out


def confidence_markdown(conf: dict | None, per_tier: int = 3) -> list[str]:
    if not conf:
        return []
    out = ["", "## 8. Start/sit confidence (statistical model)",
           f"P = probability the alternative outscores my starter this week. Pool: {conf['pool_size']} obtainable "
           "players (bench, free agents, waivers, other teams via trade). Points ~ Normal(mean, sd); sd = position CV "
           "x projection, CV measured from this league's projected-vs-actual history: " +
           ", ".join(f"{k} {v['cv']} (n={v['samples']})" for k, v in conf["model"].items()) + "."]
    decided = [sl for sl in conf["slots"] if sl.get("decision")]
    if decided:
        out.append("\n**CLOSE-CALL DECISIONS (model within 40-60%), one per slot, settled by a fixed tiebreak: "
                   "a projection edge of 1+ point or 10%, then health, then depth chart only when Sleeper lists both "
                   "players, then current lineup; no player is used in two slots.** Follow "
                   "these unless there is NEW information (injury/practice update, depth-chart change, sourced news) "
                   "that the dossier doesn't reflect:")
        out += [f"- {sl['slot']} ({sl['name']}): {sl['decision']['verdict']}. Tiebreak: {sl['decision']['reason']}."
                for sl in decided]
    cal = conf.get("calibration") or {}
    if cal.get("pairs"):
        out.append(f"Calibration so far: {cal['pairs']:,} graded pairs, Brier {cal['brier']}; " + "; ".join(
            f"{r['bucket']} predicted -> {r['actual_hit_rate']:.0%} happened (n={r['pairs']})"
            for r in cal["table"] if r["pairs"]) + ".")
    out.append("Depth column: blank = no Sleeper listing (unknown, not a demotion).")
    h = ["Alternative", "Tier", "P", "Opp", "Kickoff", "Status", "Practice", "Depth", "Mean±SD", "80th",
         "Season avg", "GP", "Returned", "Last 3 act (proj)", "OPRK", "Next 4 avg rank"]
    for s in conf["slots"]:
        out.append(f"\n**{s['slot']}: {s['name']}** ({s['opponent']} {s['kickoff']}; mean {s['mean']} ± {s['sd']}, "
                   f"80th {s['p80']}{', LOCKED' if s['locked'] else ''}{', ' + s['note'] if s['note'] else ''}"
                   f"{', GP ' + s['gp'] if s.get('gp') else ''}{', returned ' + s['returned'] if s.get('returned') else ''}"
                   f"{', next-4 avg opp rank ' + str(s['sos_next4']) if s.get('sos_next4') else ''})")
        # top few from EACH tier, so trade targets don't crowd out bench / free agents / waivers
        rows = [a for t in ("Bench", "Free agent", "Waivers", "Trade")
                for a in [x for x in s["alternatives"] if x["tier"] == t][:per_tier]]
        rows.sort(key=lambda a: a["p_outscores"], reverse=True)
        if not rows:
            out.append("- No alternatives.")
            continue
        out += [_row(h), _row([":---"] * len(h))]
        for a in rows:
            out.append(_row([a["name"] + (f" ({a['owner']})" if a["owner"] else ""), a["tier"], f"{a['p_outscores']:.0%}",
                             a["opponent"], a["kickoff"], a["status"] or "OK", a["practice"] or "-", a["depth"] or "-",
                             f"{a['mean']}±{a['sd']}", a["p80"], a["season_avg"] if a["season_avg"] is not None else "-",
                             a.get("gp") or "-", a.get("returned") or "-", a["last3"] or "-", a["oprk"] or "-",
                             a.get("sos_next4") or "-"]))
    return out


def _game(snap: dict, pro_team: str) -> str:
    from .espn_client import game_for
    g = game_for(snap or {}, pro_team or "")
    return " ".join(x for x in (g["opp"], g["kickoff"]) if x)


def intel_markdown(intel: dict | None, snap: dict | None = None) -> list[str]:
    if not intel:
        return []
    from .intel import flags
    out = ["", f"## 7. External intel (Sleeper, pulled {intel.get('fetched_at', '?')})"]
    for e in intel.get("errors", []):
        out.append(f"- Unavailable: {e}")
    fl = flags(intel)
    if fl:
        out.append("**Status disagreements / practice flags:**")
        out += [f"- {x}" for x in fl]
    rows = [r for r in intel.get("roster", []) if r["matched"]]
    if rows:
        games = {p["player_id"]: p for p in (snap or {}).get("roster", [])}
        out.append("Depth chart: blank = Sleeper has no listing (unknown, NOT a backup). WR spots: LWR1/RWR1/SWR1 "
                   "are all starters; 2+ is a backup at that spot.")
        h = ["Player", "Opp", "Kickoff", "ESPN status", "Sleeper injury", "Practice", "Depth chart"]
        out += ["", _row(h), _row([":---"] * len(h))]
        for r in rows:
            g = games.get(r["player_id"], {})
            out.append(_row([r["name"], g.get("opponent", ""), g.get("kickoff", ""), r["espn_status"],
                             (r["injury"] + (f" ({r['body_part']})" if r["body_part"] else "")) or "-",
                             r["practice"] or "-", r["depth"] or "-"]))
    for kind, title in (("trending_add", "Most added in the last 24h (all Sleeper leagues)"),
                        ("trending_drop", "Most dropped in the last 24h (all Sleeper leagues)")):
        rows = intel.get(kind, [])[:15]
        if rows:
            out.append(f"\n**{title}:** " + "; ".join(
                f"{r['name']} ({r['pos']}, {r['team']}"
                + (f" {_game(snap, r['team'])}" if _game(snap, r["team"]) else "") + f", {r['count']:,}"
                + (f", {r['injury']}" if r["injury"] else "")
                + (f", {r['in_my_league']}" if r["in_my_league"] else "") + ")" for r in rows))
    out.append("\n*Trending data courtesy of Sleeper.*")
    return out


def lineup_table_for_ai(snap: dict) -> str:
    """Compact machine-oriented roster table with ESPN slot ids for JSON lineup requests."""
    lines = ["player_id | name | pos | opp | kickoff_utc | status | proj | locked | current_slot_id | eligible_slot_ids"]
    for p in snap["roster"]:
        if p["slot_id"] == IR_SLOT:
            continue
        elig = [s for s in p["eligible_slot_ids"] if s not in NON_STARTING_SLOTS]
        lines.append(f"{p['player_id']} | {p['name']} | {p['pos']} | {p.get('opponent', '')} | {p.get('kickoff', '')} | "
                     f"{p['status'] or 'OK'}"
                     f"{' BYE' if p['on_bye'] else ''} | {p['projected']} | {p['locked']} | "
                     f"{p['slot_id']} | {elig}")
    caps = ", ".join(f"{sid} ({SLOT_NAMES.get(int(sid), sid)}) x{c}" for sid, c in snap["slot_counts"].items())
    return "\n".join(lines) + f"\n\nStarting slot capacities: {caps}\nBench slot id: 20"
