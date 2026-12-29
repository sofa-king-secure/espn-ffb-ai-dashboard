"""
FFB AI Co-Manager — Streamlit dashboard.

Launch:  python launch.py      (or: python -m streamlit run app.py)
"""
from __future__ import annotations

import html
import json
import os
import signal
import threading
from datetime import datetime

import pandas as pd
import streamlit as st

from core import cache
from core.ai_advisor import (Advisor, context_primer, gameplan_prompt, propose_actions, recommend_lineup,
                             update_prompt)
from core.auth import (AuthStatus, espn_leagues_from_history, find_cookie_db, sanitize_cookies,
                       sync_from_firefox)
from core.config import ENV_PATH, ENV_SCHEMA, data_dir, lan_ips, load_settings, mask, update_env_file
from core.dossier import build_markdown, spread_text
from core.intel import build_intel
from core.confidence import build_confidence
from core.espn_client import (game_for, EspnError, IR_SLOT, NON_STARTING_SLOTS, SLOT_NAMES, UNSTARTABLE,
                              build_snapshot, connect, discover_my_teams)
from core import actions as act, espn_writer, lineup
from core.report_docx import build_docx

APP_TITLE = "ESPN FFB AI Analyzer"
st.set_page_config(page_title=APP_TITLE, page_icon="🏈", layout="wide")

# ---------------------------------------------------------------- look & feel
# System font stacks only: nothing is fetched from a third-party CDN.
st.markdown("""
<style>
:root { --red:#cc0000; --ink:#121213; --nav:#1d1e1f; --page:#edeef0; --rule:#dcdddf; --muted:#6c6d6f;
        --good:#008a00; --shadow:0 1px 3px rgba(0,0,0,.12); }
[data-testid="stAppViewContainer"], [data-testid="stMain"] { background: var(--page); }
header[data-testid="stHeader"] { background: transparent; }
.block-container { padding-top: 1rem; max-width: none; padding-left: 2.5rem; padding-right: 2.5rem; }
.num { font-variant-numeric: tabular-nums; }

/* top bar: dark nav strip with a slanted red title block */
.topbar { background:var(--nav); display:flex; align-items:stretch; height:58px; border-radius:6px;
          overflow:hidden; margin-bottom:1rem; box-shadow:var(--shadow); }
.topbar .brand { background:var(--red); display:flex; align-items:center; padding:0 2.6rem 0 1.3rem;
                 clip-path:polygon(0 0,100% 0,calc(100% - 26px) 100%,0 100%); }
.topbar .brand span { color:#fff; font-weight:900; font-style:italic; font-size:1.3rem; letter-spacing:-.01em;
                      text-transform:uppercase; white-space:nowrap; }
.topbar .section { color:#fff; font-weight:700; font-size:.95rem; display:flex; align-items:center; padding:0 1rem; }

/* scoreboard card */
.board { background:#fff; border-radius:6px; box-shadow:var(--shadow); border-top:4px solid var(--red);
         padding:1rem 1.5rem 1.1rem; margin-bottom:.8rem; display:grid; grid-template-columns:1fr auto 1fr;
         align-items:center; gap:1.5rem; }
.board .side { line-height:1.1; } .board .side.right { text-align:right; }
.board .team { font-size:1rem; font-weight:700; color:var(--ink); }
.board .proj { font-size:2.9rem; font-weight:800; color:var(--ink); line-height:1.05; }
.board .live { font-size:.8rem; color:var(--muted); }
.board .mid { text-align:center; }
.board .spread { font-size:1.05rem; font-weight:800; text-transform:uppercase; letter-spacing:.01em; }
.board .spread.fav { color:var(--good); } .board .spread.dog { color:var(--red); }
.board .wk { font-size:.78rem; color:var(--muted); margin-top:.25rem; }
.pill { display:inline-block; padding:.05rem .4rem; background:var(--page); border-radius:3px; font-size:.75rem;
        font-weight:600; color:var(--muted); margin-left:.35rem; vertical-align:middle; }

/* headline-style alerts and pending-move cards */
.alert { background:#fff; border-radius:6px; box-shadow:var(--shadow); border-left:4px solid var(--rule);
         padding:.5rem .8rem; margin:.3rem 0; font-size:.92rem; font-weight:500; color:var(--ink); }
.alert.critical { border-left-color:var(--red); } .alert.warning { border-left-color:#e8a200; }
.move { background:#fff; border-radius:6px; box-shadow:var(--shadow); padding:.7rem .9rem; height:100%;
        font-size:.88rem; color:var(--ink); }
.move b { font-size:.95rem; } .move .in { color:var(--good); } .move .out { color:var(--red); }

/* tabs as the section nav, panels as white cards */
[data-testid="stTabs"] [role="tablist"] { gap:1.5rem; }
[data-testid="stTab"] p { font-weight:700; font-size:.95rem; }
[data-testid="stTabPanel"] { background:#fff; border-radius:6px; box-shadow:var(--shadow);
                              padding:1.1rem 1.3rem 1.3rem; margin-top:.5rem; }
[data-testid="stHeading"] h3 { font-weight:800; font-size:1.1rem; border-bottom:1px solid var(--rule);
                               padding-bottom:.45rem; }
[data-testid="stSidebarUserContent"] h3 { text-transform:uppercase; font-size:.9rem;
                               letter-spacing:.03em; border-bottom:2px solid var(--red); }
</style>
""", unsafe_allow_html=True)

STATUS_COLORS = {"Q": "#fff4cc", "D": "#ffe0c7", "O": "#fbd3d3", "IR": "#fbd3d3", "SSPD": "#fbd3d3",
                 "DTD": "#fff1c2", "P": "#e8f2df"}
PROFILE_LABELS = {"floor": "Floor — conservative", "ceiling": "Ceiling — aggressive"}
FOCUS_OPTIONS = {"current_week": "Waiver adds for this week's need",
                 "stashes": "Long-term handcuffs / stashes",
                 "faab": "Conserve FAAB budget"}


# ---------------------------------------------------------------- state
def _init_state():
    defaults = dict(snapshot=None, dossier="", ai_report="", ai_model="", advisor=None, advisor_sig=None,
                    chat=[], auth=None, candidate=None, candidate_src="", ai_rationale="",
                    write_result=None, loaded_from="")
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)
    if st.session_state.snapshot is None:  # FR-1.2: open instantly on the last cached run
        s = load_settings()
        run = cache.load_run(league_id=s.league_id, team_id=s.team_id)  # scoped by file name
        if run:
            _adopt_run(run, "cache")


def _adopt_run(run: dict, source: str):
    st.session_state.snapshot = run["snapshot"]
    st.session_state.dossier = run.get("dossier_md", "")
    st.session_state.ai_report = run.get("ai_report", "")
    st.session_state.ai_model = run.get("ai_model", "")
    st.session_state.candidate = None
    st.session_state.write_result = None
    st.session_state.loaded_from = source


settings = load_settings()
_init_state()


def _advisor(profile: str, focus: list[str]) -> Advisor:
    sig = (settings.ai_provider, profile, tuple(sorted(focus)),
           settings.gemini_model, settings.anthropic_model, settings.openai_model)
    if st.session_state.advisor is None or st.session_state.advisor_sig != sig:
        st.session_state.advisor = Advisor(settings, profile, focus)
        st.session_state.advisor_sig = sig
        st.session_state.chat = []
    return st.session_state.advisor


def _pull_espn(week_offset: int) -> tuple[dict, str]:
    """Fresh ESPN snapshot + Sleeper intel + confidence + dossier (no AI). Call inside st.status."""
    st.write("Connecting to ESPN…")
    league, team = connect(settings)
    st.write("Pulling matchup, roster, pending moves, waiver wire…")
    snap = build_snapshot(league, team, settings, week_offset=week_offset)
    if settings.sleeper_intel:
        st.write("Pulling Sleeper injury, practice, depth-chart and trending data…")
        snap["intel"] = build_intel(snap)
        for err in snap["intel"]["errors"]:
            st.write(f"→ {err}")
    st.write("Scoring start/sit confidence across every obtainable player…")
    try:
        snap["confidence"] = build_confidence(league, snap)
    except Exception as exc:
        st.write(f"→ Confidence model skipped: {exc}")
    snap["action_notes"] = act.reconcile(settings.league_id, settings.team_id, snap) \
        if snap["meta"].get("mode") != "next" else []
    for note in snap["action_notes"]:
        st.write(f"→ {note}")
    snap["actions_outstanding"] = [act.describe(e) for e in act.load_log(settings.league_id, settings.team_id)
                                   if e.get("state") in act.BLOCKING]
    return snap, build_markdown(snap)


def _roster_changes(old: dict, new: dict) -> list[str]:
    """Plain-language diff between two snapshots: adds, drops, lineup moves, pending moves."""
    if not old:
        return []
    from core.espn_client import SLOT_NAMES as _SN
    before = {p["player_id"]: p for p in old.get("roster", [])}
    after = {p["player_id"]: p for p in new.get("roster", [])}
    out = [f"Added {p['name']} ({p['pos']}, {p['pro_team']}) to {_SN.get(p['slot_id'], p['slot'])}"
           for pid, p in after.items() if pid not in before]
    out += [f"Dropped {p['name']} ({p['pos']}, {p['pro_team']})" for pid, p in before.items() if pid not in after]
    out += [f"Moved {p['name']}: {before[pid]['slot']} -> {p['slot']}"
            for pid, p in after.items() if pid in before and before[pid]["slot_id"] != p["slot_id"]]
    old_pending = {pm.get("id") for pm in old.get("pending", [])}
    for pm in new.get("pending", []):
        if pm.get("id") not in old_pending:
            ins, outs = ", ".join(pm["incoming"]) or "-", ", ".join(pm["outgoing"]) or "-"
            out.append(f"New pending {pm['type'].lower()} ({pm['status'].lower()}, processes {pm['process_date']}): "
                       f"in {ins}; out {outs}")
    return out


# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.markdown("### Controls")
    run_live = st.button("Run analysis", type="primary", width="stretch",
                         help="Firefox cookie sync → ESPN pull → optional AI game plan")
    week_mode = st.segmented_control("Week", ["current", "next"], default="current",
                                     format_func=lambda k: {"current": "This week", "next": "Next week"}[k],
                                     help="Next week is analysis only: ESPN won't accept lineup changes until it's current.") or "current"
    include_ai = st.toggle("Include AI game plan", value=settings.ai_key_present(),
                           disabled=not settings.ai_key_present(),
                           help="Off = fast ESPN-only refresh. Needs an API key for the selected provider.")

    auth = st.session_state.auth or (AuthStatus("cookies_active", "Using .env cookies.")
                                     if not settings.missing else
                                     AuthStatus("missing", "Not set: " + ", ".join(settings.missing)))
    icon = {"firefox_synced": "🟢", "cookies_active": "🟢", "missing": "⚪", "expired": "🔴", "error": "🟠"}
    st.caption(f"{icon.get(auth.state, '⚪')} **{auth.label}** — {auth.message}")

    runs = cache.list_runs(settings.league_id, settings.team_id)
    if runs:
        pick = st.selectbox("Cached runs", runs, format_func=cache.run_label)
        if st.button("Load cached run", width="stretch"):
            _adopt_run(cache.load_run(pick), "cache")
            st.rerun()

    st.divider()
    profile = st.segmented_control("Risk profile", list(PROFILE_LABELS), default="floor",
                                   format_func=lambda k: PROFILE_LABELS[k]) or "floor"
    focus = [k for k, label in FOCUS_OPTIONS.items() if st.checkbox(label, value=(k == "current_week"))]
    st.caption(f"AI: **{settings.ai_provider}** · writes "
               f"{'**enabled**' if settings.enable_lineup_writes else 'disabled'}")

    st.divider()
    if st.button("Shut down app", width="stretch"):
        st.session_state.confirm_shutdown = True
    if st.session_state.get("confirm_shutdown"):
        st.warning("Stop the local server?")
        y, n = st.columns(2)
        if y.button("Shut down", type="primary"):
            st.success("Server stopped. You can close this tab.")
            # short delay so the message reaches the browser before the process exits
            threading.Timer(0.75, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        if n.button("Cancel"):
            st.session_state.confirm_shutdown = False
            st.rerun()


# ---------------------------------------------------------------- live run
if run_live:
    with st.status("Running analysis…", expanded=True) as status:
        try:
            st.write("Syncing ESPN session from Firefox…")
            st.session_state.auth = sync_from_firefox(settings)
            st.write(f"→ {st.session_state.auth.message}")
            snap, dossier = _pull_espn(1 if week_mode == "next" else 0)
            cache.save_run(snap, dossier)
            _adopt_run({"snapshot": snap, "dossier_md": dossier}, "live")
            st.session_state.advisor = None
            if include_ai:
                st.write(f"Requesting game plan from {settings.ai_provider}…")
                try:
                    adv = _advisor(profile, focus)
                    prev, prev_at = cache.previous_report(settings.league_id, settings.team_id, snap["meta"]["week"])
                    st.session_state.ai_report = adv.send(gameplan_prompt(dossier, prev, prev_at))
                    st.session_state.ai_model = adv.model_used
                    cache.update_latest_report(st.session_state.ai_report, adv.model_used,
                                               settings.league_id, settings.team_id)
                except Exception as exc:
                    st.warning(f"ESPN data saved; AI step failed: {exc}")
            status.update(label="Analysis complete", state="complete", expanded=False)
        except EspnError as exc:
            if exc.kind == "auth":
                st.session_state.auth = AuthStatus("expired", "ESPN rejected the cookies. Log in to ESPN in Firefox, then re-run.")
            status.update(label=f"ESPN error: {exc}", state="error")
        except Exception as exc:  # AI or network failure: keep ESPN data if we got it
            status.update(label=f"Run failed: {exc}", state="error")


snap = st.session_state.snapshot

# ---------------------------------------------------------------- header
st.markdown(f'<div class="topbar"><div class="brand"><span>{html.escape(APP_TITLE)}</span></div>'
            '<div class="section">Fantasy Football</div></div>', unsafe_allow_html=True)
if snap:
    m, mu = snap["meta"], snap["matchup"]
    esc = html.escape
    cls = "fav" if mu["spread"] > 0 else ("dog" if mu["spread"] < 0 else "")
    st.markdown(f"""
<div class="board">
  <div class="side"><div class="team">{esc(m['team_name'])} <span class="pill">{m['record']}</span></div>
    <div class="proj num">{mu['my_projected']:.1f}</div><div class="live num">live {mu['my_score']:.1f}</div></div>
  <div class="mid"><div class="spread {cls} num">{spread_text(mu['spread'])}</div>
    <div class="wk">Week {m['week']}{' · <b>upcoming, analysis only</b>' if m.get('mode') == 'next' else ''} · {'playoffs' if mu.get('is_playoff') else 'regular season'} · data {m['fetched_at'].replace('T', ' ')}
    ({st.session_state.loaded_from})</div></div>
  <div class="side right"><div class="team">{esc(mu['opponent'])}</div>
    <div class="proj num">{mu['opp_projected']:.1f}</div><div class="live num">live {mu['opp_score']:.1f}</div></div>
</div>""", unsafe_allow_html=True)

    if snap["pending"]:
        cols = st.columns(min(len(snap["pending"]), 3))
        for i, pm in enumerate(snap["pending"]):
            with cols[i % len(cols)]:
                ins = "<br>".join(f"<span class='in'>+ {esc(x)}</span>" for x in pm["incoming"])
                outs = "<br>".join(f"<span class='out'>− {esc(x)}</span>" for x in pm["outgoing"])
                bid = f" · ${pm['bid']}" if pm.get("bid") else ""
                st.markdown(f"<div class='move'><b>{pm['type'].title()}</b> · {pm['status'].title()}{bid}<br>"
                            f"Processes <span class='num'>{pm['process_date']}</span> · {esc(pm['partner'])}<br>{ins}"
                            f"{'<br>' if ins and outs else ''}{outs}</div>", unsafe_allow_html=True)
    for a in snap["alerts"]:
        st.markdown(f"<div class='alert {a['level']}'>{esc(a['text'])}</div>", unsafe_allow_html=True)
else:
    st.info("No data yet. Fill in the **Configuration** tab, then press **Run analysis**.")

tabs = st.tabs(["Lineup", "Recommended lineup", "Confidence", "Waiver wire", "AI strategy", "Actions", "Export",
                "Configuration"])


def _fit(rows: int) -> int:
    """Pixel height that shows every row, so tables grow instead of scrolling inside a box."""
    return 38 + 35 * max(rows, 1)


def _styled(df: pd.DataFrame):
    def color(v):
        return f"background-color: {STATUS_COLORS[v]}" if v in STATUS_COLORS else ""
    return df.style.map(color, subset=["Status"]).format({"Proj": "{:.1f}", "Pts": "{:.1f}"})


def _roster_df(players):
    intel = {r["player_id"]: r for r in ((st.session_state.snapshot or {}).get("intel") or {}).get("roster", [])}
    rows = []
    for p in players:
        row = {"Slot": p["slot"], "Player": p["name"] + (" 🔒" if p["locked"] else ""), "Pos": p["pos"],
               "Team": p["pro_team"], "Opp": p["opponent"], "Kickoff": p.get("kickoff", ""),
               "Status": p["status"] or "", "Proj": p["projected"],
               "Pts": p["actual"]}
        if intel:
            i = intel.get(p["player_id"], {})
            row["Practice"] = i.get("practice", "")
            row["Depth"] = i.get("depth", "")
        rows.append(row)
    return pd.DataFrame(rows)


def _slot_units(slot_counts: dict) -> list[int]:
    order = [0, 2, 4, 6, 3, 5, 23, 7, 16, 17]
    counts = lineup.normalize_slot_counts(slot_counts)
    units = []
    for s in order + [s for s in counts if s not in order]:
        units += [s] * counts.get(s, 0)
    return units


# ---------------------------------------------------------------- Lineup tab
with tabs[0]:
    if not snap:
        st.caption("Run an analysis first.")
    else:
        starters = [p for p in snap["roster"] if p["slot_id"] not in NON_STARTING_SLOTS]
        bench = [p for p in snap["roster"] if p["slot_id"] == 20]
        ir = [p for p in snap["roster"] if p["slot_id"] == IR_SLOT]
        c1, c2 = st.columns([1.25, 1])
        with c1:
            st.subheader("Starting lineup")
            st.dataframe(_styled(_roster_df(starters)), hide_index=True, width="stretch")
            st.caption(f"Roster projection (healthy starters): **{lineup.projected_total(snap['roster'])}** · "
                       f"ESPN matchup projection: **{snap['matchup']['my_projected']}**")
        with c2:
            st.subheader("Bench")
            st.dataframe(_styled(_roster_df(bench)), hide_index=True, width="stretch")
            if ir:
                st.subheader("IR")
                st.dataframe(_styled(_roster_df(ir)), hide_index=True, width="stretch")

        h2h = (snap.get("confidence") or {}).get("head_to_head")
        if h2h:
            st.subheader(f"Head-to-head vs {h2h['opponent']}")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Win probability (model)", f"{h2h['win_probability']:.0%}")
            m2.metric("Model totals", f"{h2h['my_total']:.1f} vs {h2h['opp_total']:.1f}")
            m3.metric("Slots favored", f"{h2h['slots_favored']} of {h2h['slots']}")
            m4.metric("ESPN spread", spread_text(snap["matchup"]["spread"]))
            hd = pd.DataFrame([{
                "Slot": r["slot"], "Mine": r["mine"], "My game": r["mine_game"],
                "My mean ± sd": f"{r['mine_mean']:.1f} ± {r['mine_sd']:.1f}",
                "P(I win slot)": r["p_mine"],
                "Theirs": r["theirs"], "Their game": r["theirs_game"],
                "Their mean ± sd": f"{r['theirs_mean']:.1f} ± {r['theirs_sd']:.1f}"} for r in h2h["rows"]])
            st.dataframe(hd, hide_index=True, width="stretch", height=_fit(len(hd)),
                         column_config={"P(I win slot)": st.column_config.ProgressColumn(format="percent",
                                                                                         min_value=0, max_value=1)})
            st.caption("Same model as the Confidence tab: each starter vs. the opponent's starter in the same slot "
                       "type, and the team win probability from both lineups' combined range (players treated as "
                       "independent, so real games swing a bit more)."
                       + (" Some games have kicked off: this is the pregame view; the scoreboard has the live score."
                          if h2h.get("games_started") else ""))

        with st.expander("Scenario tester — swap players and see the projected total", expanded=False):
            roster = snap["roster"]
            movable = [p for p in roster if not p["locked"] and p["slot_id"] != IR_SLOT]
            by_id = {p["player_id"]: p for p in roster}
            current_by_slot: dict[int, list] = {}
            for p in roster:
                current_by_slot.setdefault(p["slot_id"], []).append(p["player_id"])
            target = {p["player_id"]: p["slot_id"] for p in roster}
            for p in movable:
                target[p["player_id"]] = 20
            chosen, cols = [], st.columns(3)
            for i, slot in enumerate(_slot_units(snap["slot_counts"])):
                locked_pid = next((pid for pid in current_by_slot.get(slot, [])
                                   if by_id[pid]["locked"] and pid not in chosen), None)
                if locked_pid is not None:
                    chosen.append(locked_pid)
                    cols[i % 3].text_input(SLOT_NAMES.get(slot, slot), by_id[locked_pid]["name"] + " 🔒",
                                           disabled=True, key=f"lock_{i}")
                    continue
                options = [None] + [p["player_id"] for p in movable if slot in p["eligible_slot_ids"]]
                default_pid = next((pid for pid in current_by_slot.get(slot, [])
                                    if pid in options and pid not in chosen), None)
                pick = cols[i % 3].selectbox(
                    SLOT_NAMES.get(slot, slot), options, index=options.index(default_pid),
                    format_func=lambda pid: "— empty —" if pid is None else
                    f"{by_id[pid]['name']} ({by_id[pid].get('opponent', '')} {by_id[pid].get('kickoff', '')}, "
                    f"{by_id[pid]['status'] or 'OK'}, {by_id[pid]['projected']})",
                    key=f"scen_{i}_{slot}")
                if pick is not None:
                    chosen.append(pick)
                    target[pick] = slot
            dupes = {by_id[p]["name"] for p in chosen if chosen.count(p) > 1}
            base, sim = lineup.projected_total(roster), lineup.projected_total(roster, target)
            st.metric("Simulated projection", f"{sim:.1f}", f"{sim - base:+.1f} vs current")
            if dupes:
                st.error("Same player in two slots: " + ", ".join(sorted(dupes)))
            elif st.button("Send this scenario to the Apply panel"):
                st.session_state.candidate, st.session_state.candidate_src = target, "Scenario tester"
                st.success("Loaded into the Recommended lineup tab.")


# ---------------------------------------------------------------- Recommended lineup tab
with tabs[1]:
    if not snap:
        st.caption("Run an analysis first.")
    else:
        roster = snap["roster"]
        src = st.radio("Recommendation source", ["Optimizer (projections)", "AI recommendation", "Scenario tester"],
                       horizontal=True)
        rationale = ""
        if src == "Optimizer (projections)":
            target = lineup.optimize(roster, snap["slot_counts"], profile)
            st.caption("Exact assignment over ESPN projections. Q/D players are discounted by risk profile; "
                       "O/IR/bye players score zero. Locked and IR players are never moved.")
        elif src == "AI recommendation":
            if not settings.ai_key_present():
                st.warning("Set an AI key in Configuration first.")
                target = None
            else:
                if st.button("Ask AI for a lineup"):
                    try:
                        with st.spinner("Asking the model…"):
                            starters, st.session_state.ai_rationale = recommend_lineup(
                                _advisor(profile, focus), snap, profile)
                        t = {p["player_id"]: (p["slot_id"] if p["locked"] or p["slot_id"] == IR_SLOT else 20)
                             for p in roster}
                        t.update({pid: slot for pid, slot in starters.items() if pid in t})
                        st.session_state.candidate, st.session_state.candidate_src = t, "AI recommendation"
                    except Exception as exc:
                        st.error(f"AI lineup failed: {exc}")
                target = st.session_state.candidate if st.session_state.candidate_src == "AI recommendation" else None
                rationale = st.session_state.ai_rationale if target else ""
        else:
            target = st.session_state.candidate if st.session_state.candidate_src == "Scenario tester" else None
            if target is None:
                st.caption("Build one in Lineup → Scenario tester.")

        if target:
            errors = lineup.validate(roster, target, snap["slot_counts"])
            moves = lineup.diff(roster, target)
            st.session_state.export_moves = moves if not errors else None
            base, new = lineup.projected_total(roster), lineup.projected_total(roster, target)
            c1, c2, c3 = st.columns(3)
            c1.metric("Current projection", f"{base:.1f}")
            c2.metric("Recommended projection", f"{new:.1f}", f"{new - base:+.1f}")
            c3.metric("Slot changes", len(moves))
            if rationale:
                st.info(rationale)

            by_id = {p["player_id"]: p for p in roster}
            rows = []
            for slot in _slot_units(snap["slot_counts"]):
                rows.append({"Slot": SLOT_NAMES.get(slot, slot), "slot_id": slot})
            cur_fill, rec_fill = {}, {}
            for p in roster:
                cur_fill.setdefault(p["slot_id"], []).append(p)
                rec_fill.setdefault(target.get(p["player_id"], p["slot_id"]), []).append(p)
            for r in rows:
                cur = cur_fill.get(r["slot_id"], [])
                rec = rec_fill.get(r["slot_id"], [])
                cp = cur.pop(0) if cur else None
                rp = rec.pop(0) if rec else None
                r["Current"] = f"{cp['name']} ({cp['projected']}, {cp.get('opponent', '')} {cp.get('kickoff', '')})" if cp else "—"
                r["Recommended"] = f"{rp['name']} ({rp['projected']}, {rp.get('opponent', '')} {rp.get('kickoff', '')})" if rp else "—"
                r["Change"] = "" if (cp and rp and cp["player_id"] == rp["player_id"]) else "●"
            st.dataframe(pd.DataFrame(rows).drop(columns="slot_id"), hide_index=True, width="stretch")

            if errors:
                st.error("This lineup is not legal:\n\n- " + "\n- ".join(errors))
            elif not moves:
                st.success("Your current lineup already matches this recommendation.")
            else:
                st.markdown("#### Apply to ESPN")
                problems = espn_writer.preflight(snap, moves, settings)
                with st.expander("Exact request that will be sent"):
                    payload = espn_writer.build_payload(snap, moves, settings)
                    payload_view = dict(payload, memberId=mask(payload["memberId"]))
                    st.json(payload_view)
                    st.caption("ESPN has no server-side dry run; this preview is the dry run. "
                               "The change is atomic: all moves land or none do.")
                if problems:
                    st.warning("Can't apply yet:\n\n- " + "\n- ".join(problems))
                confirm = st.checkbox("I understand this changes my live ESPN lineup via ESPN's unofficial API.")
                if st.button("Apply lineup to ESPN", type="primary", disabled=bool(problems) or not confirm):
                    with st.spinner("Submitting and reading back…"):
                        st.session_state.write_result = espn_writer.submit(snap, moves, settings)
                res = st.session_state.write_result
                if res:
                    (st.success if res.get("ok") else st.error)(res.get("message") or "; ".join(res.get("problems", [])))
                    if res.get("verify", {}).get("details"):
                        st.dataframe(pd.DataFrame(res["verify"]["details"]), hide_index=True)
                    if res.get("ok"):
                        st.caption("Press **Run analysis** to refresh the dashboard from ESPN.")


# ---------------------------------------------------------------- Confidence tab
with tabs[2]:
    conf = (snap or {}).get("confidence")
    if not snap:
        st.caption("Run an analysis first.")
    elif not conf:
        st.caption("No confidence data in this run. Press Run analysis to build it.")
    else:
        st.caption(f"Chance each alternative outscores your starter this week, across {conf['pool_size']} players you "
                   "could field: your bench, free agents, waivers, and other teams' rosters (via trade). "
                   f"Built {conf['built_at'].replace('T', ' ')}.")
        slots = conf["slots"]
        pick = st.selectbox("Starter", range(len(slots)),
                            format_func=lambda i: f"{slots[i]['slot']} · {slots[i]['name']}"
                                                  f"{' 🔒' if slots[i]['locked'] else ''}")
        s0 = slots[pick]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Projection", f"{s0['projected']:.1f}")
        c2.metric("Model mean ± sd", f"{s0['mean']:.1f} ± {s0['sd']:.1f}")
        c3.metric("80th percentile", f"{s0['p80']:.1f}")
        c4.metric("Opp / kickoff", f"{s0['opponent'] or '-'}", s0["kickoff"] or None, delta_color="off")
        if s0["note"]:
            st.caption(f"Adjusted {s0['note']}.")
        if s0.get("decision"):
            st.info(f"**Close-call decision:** {s0['decision']['verdict']}. Tiebreak: {s0['decision']['reason']}.")
            if len(s0.get("close_calls", [])) > 1:
                st.caption("Comparisons in the 40–60% band: " + " · ".join(
                    f"{c['alt']} {c['p_outscores']:.0%} → {c['verdict']}" for c in s0["close_calls"]))
        tiers = st.pills("Show", ["Bench", "Free agent", "Waivers", "Trade"], selection_mode="multi",
                         default=["Bench", "Free agent", "Waivers", "Trade"]) or []
        avail = s0.get("available_by_tier") or {}
        if avail:
            st.caption("Eligible: " + " · ".join(f"{t} {n}" for t, n in avail.items())
                       + " (top 25 per tier shown, best first)")
        alts = pd.DataFrame([a for a in s0["alternatives"] if a["tier"] in tiers])
        if alts.empty:
            st.caption("No alternatives in the selected tiers.")
        else:
            alts["Player"] = alts["name"] + alts["owner"].apply(lambda o: f" ({o})" if o else "")
            view = alts.rename(columns={"p_outscores": "P(outscores)", "tier": "Tier", "pos": "Pos", "pro_team": "Team",
                                        "opponent": "Opp", "kickoff": "Kickoff", "status": "Status",
                                        "practice": "Practice", "depth": "Depth", "projected": "Proj",
                                        "mean": "Mean", "sd": "SD", "p80": "80th pct", "season_avg": "Season avg",
                                        "last3": "Last 3: actual (proj)", "oprk": "OPRK", "pct_owned": "% Rost",
                                        "gp": "GP", "returned": "Returned", "sos_next4": "Next 4 opp rank"})
            for col in ("GP", "Returned", "Next 4 opp rank"):  # runs cached before these existed
                if col not in view.columns:
                    view[col] = None
            st.dataframe(view[["Player", "Tier", "P(outscores)", "Pos", "Team", "Opp", "Kickoff", "Status", "Practice",
                               "Depth", "Proj", "Mean", "SD", "80th pct", "Season avg", "GP", "Returned",
                               "Last 3: actual (proj)", "OPRK", "Next 4 opp rank", "% Rost"]],
                         hide_index=True, width="stretch", height=_fit(len(view)),
                         column_config={"Player": st.column_config.Column(pinned=True),
                                        "P(outscores)": st.column_config.ProgressColumn(format="percent",
                                                                                        min_value=0, max_value=1)})
        with st.expander("Model and calibration"):
            dg = conf.get("diagnostics") or {}
            if dg:
                st.caption(f"History: {dg.get('box_samples', 0):,} projected-vs-actual samples from box scores of weeks "
                           f"{', '.join(map(str, dg.get('box_weeks', []))) or 'none'}; player cards for "
                           f"{dg.get('card_players', 0)} players.")
                for err in dg.get("errors", []):
                    st.warning(err)
            cal = conf["calibration"]
            if cal["pairs"]:
                st.caption(f"Scored {cal['pairs']:,} same-position pairs from weeks {', '.join(map(str, cal['weeks']))}. "
                           f"Brier score {cal['brier']} (lower is better; 0.25 = coin flip). A well-calibrated model's "
                           "actual hit rate tracks its predicted rate in each row.")
                st.dataframe(pd.DataFrame(cal["table"]).rename(columns={
                    "bucket": "Predicted", "pairs": "Pairs", "avg_predicted": "Avg predicted",
                    "actual_hit_rate": "Actually happened"}), hide_index=True, width="stretch")
            else:
                st.caption("No graded weeks yet. Each live run logs predictions; once a logged week's games are "
                           "played, the next run grades them here.")
            st.dataframe(pd.DataFrame([{"Pos": k, "CV used": v["cv"], "Measured CV": v["empirical_cv"],
                                        "History samples": v["samples"], "Prior CV": v["prior_cv"]}
                                       for k, v in conf["model"].items()]), hide_index=True, width="stretch")
            st.caption("SD = CV × projection, measured from your league's projected-vs-actual history and blended "
                       "with a prior until there's enough data. Injury/practice cuts to the mean are fixed "
                       "assumptions (Q ×0.85, D ×0.35, DNP ×0.85, Limited ×0.95; Out/IR/bye = 0). "
                       "OPRK is ESPN's opponent rank vs. the position, shown for context only: ESPN's projection "
                       "already includes the matchup, so it isn't counted twice.")


# ---------------------------------------------------------------- Waiver tab
with tabs[3]:
    if not snap:
        st.caption("Run an analysis first.")
    else:
        fa = pd.DataFrame(snap["free_agents"])
        c1, c2, c3 = st.columns([2, 2.5, 0.9])
        pos = c1.pills("Position", ["ALL", "QB", "RB", "WR", "TE", "D/ST", "K"], default="ALL") or "ALL"
        mode = c2.segmented_control("View", ["High-add velocity", "Sub-35% sleepers", "Projection"],
                                    default="High-add velocity") or "High-add velocity"
        hide_out = c3.toggle("Hide O/IR", value=True)
        if fa.empty:
            st.caption("No free agents returned.")
        else:
            view = fa if pos == "ALL" else fa[fa["pos"] == pos]
            if hide_out:
                view = view[~view["status"].isin(list(UNSTARTABLE))]
            if fa["pct_change"].isna().all():
                st.warning("ESPN returned no % change values in this pull, so velocity sort falls back to projection.")
            chg = view["pct_change"].fillna(0)
            if mode == "High-add velocity":
                view = view.assign(_k=chg).sort_values(["_k", "projected"], ascending=False)
            elif mode == "Sub-35% sleepers":
                view = view[view["pct_owned"] < 35].assign(_k=chg).sort_values(["_k", "projected"], ascending=False)
                st.caption("Under 35% rostered, ranked by ownership momentum then projection. ESPN's free-agent "
                           "feed doesn't include targets or snap share, so ask the AI tab about role/handcuff value.")
            else:
                view = view.sort_values("projected", ascending=False)
            if "kickoff" not in view.columns:  # runs cached before kickoff times existed
                view = view.assign(kickoff="")
            sa = (snap.get("schedule_ahead") or {}).get("players") or {}
            view = view.assign(next4=view["player_id"].map(lambda i: (sa.get(str(i)) or {}).get("avg_rank")))
            show = view.head(40).rename(columns={"name": "Player", "pos": "Pos", "pro_team": "Team", "opponent": "Opp",
                                                 "next4": "Next 4 opp rank",
                                                 "kickoff": "Kickoff",
                                                 "projected": "Proj", "pct_owned": "% Rost", "pct_change": "% Chg",
                                                 "status": "Status", "on_waivers": "On waivers"})
            st.dataframe(show[["Player", "Pos", "Team", "Opp", "Kickoff", "Proj", "Next 4 opp rank", "% Rost", "% Chg",
                               "Status", "On waivers"]],
                         hide_index=True, width="stretch", height=_fit(len(show)),
                         column_config={
                             "% Rost": st.column_config.ProgressColumn(format="%.1f%%", min_value=0, max_value=100),
                             "% Chg": st.column_config.NumberColumn(format="%+.2f%%"),
                             "Proj": st.column_config.NumberColumn(format="%.1f")})
        intel = snap.get("intel") or {}
        if intel.get("trending_add"):
            with st.expander("Trending on Sleeper: most added in the last 24h, across all Sleeper leagues"):
                tr = pd.DataFrame(intel["trending_add"])
                tr["Opp"] = tr["team"].map(lambda t: game_for(snap, t)["opp"])
                tr["Kickoff"] = tr["team"].map(lambda t: game_for(snap, t)["kickoff"])
                st.dataframe(tr.rename(columns={
                    "name": "Player", "pos": "Pos", "team": "Team", "count": "Adds", "injury": "Injury",
                    "in_my_league": "In my league"})[["Player", "Pos", "Team", "Opp", "Kickoff", "Adds", "Injury",
                                                      "In my league"]],
                    hide_index=True, width="stretch", height=_fit(len(tr)))
                st.caption("Trending data courtesy of Sleeper. A blank 'In my league' usually means another "
                           "team has him, or he's outside the free-agent pool pulled from ESPN.")


# ---------------------------------------------------------------- AI strategy tab
with tabs[4]:
    if not snap:
        st.caption("Run an analysis first.")
    elif not settings.ai_key_present():
        st.warning(f"No key configured for provider '{settings.ai_provider}'. Add one in Configuration.")
        if st.session_state.ai_report:
            st.markdown(st.session_state.ai_report)
    else:
        top = st.columns([1, 1, 3])
        if top[0].button("Generate game plan", type="primary"):
            try:
                with st.spinner(f"Asking {settings.ai_provider}…"):
                    adv = _advisor(profile, focus)
                    adv.history, adv._gemini_chat = [], None
                    st.session_state.chat = []
                    prev, prev_at = cache.previous_report(settings.league_id, settings.team_id, snap["meta"]["week"])
                    st.session_state.ai_report = adv.send(gameplan_prompt(st.session_state.dossier, prev, prev_at))
                    st.session_state.ai_model = adv.model_used
                    cache.update_latest_report(st.session_state.ai_report, adv.model_used,
                                               settings.league_id, settings.team_id)
            except Exception as exc:
                st.error(f"AI request failed: {exc}")
        if top[1].button("Reset chat"):
            st.session_state.advisor = None
            st.session_state.chat = []
        top[2].caption(f"Profile: **{PROFILE_LABELS[profile]}** · Focus: "
                       f"{', '.join(FOCUS_OPTIONS[f] for f in focus) or 'none'}")

        if st.session_state.ai_report:
            with st.container(border=True):
                st.caption(f"Game plan · {st.session_state.ai_model or settings.ai_provider}")
                st.markdown(st.session_state.ai_report)

        st.markdown("#### Ask a follow-up")
        for msg in st.session_state.chat:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])
        question = st.chat_input("e.g. Who's the pivot if my questionable WR sits?")
        if question:
            st.session_state.chat.append({"role": "user", "content": question})
            try:
                adv = _advisor(profile, focus)
                if not adv.history:  # seed context once per advisor
                    adv.send(context_primer(st.session_state.dossier, st.session_state.ai_report))
                with st.spinner("Thinking…"):
                    answer = adv.send(question)
            except Exception as exc:
                answer = f"AI request failed: {exc}"
            st.session_state.chat.append({"role": "assistant", "content": answer})
            st.rerun()

        st.divider()
        st.caption("Made some of the moves? **Update AI** re-pulls your team from ESPN, works out what changed "
                   "(adds, drops, lineup moves, new pending claims) and has the AI continue from its last plan, "
                   "keeping this conversation.")
        if st.button("Update AI", type="primary", key="update_ai"):
            old_snap, old_dossier = st.session_state.snapshot, st.session_state.dossier
            old_report = st.session_state.ai_report
            week_offset = 1 if ((old_snap or {}).get("meta") or {}).get("mode") == "next" else 0
            updated = False
            with st.status("Updating from ESPN…", expanded=True) as status:
                try:
                    st.session_state.auth = sync_from_firefox(settings)
                    new_snap, new_dossier = _pull_espn(week_offset)
                    changes = _roster_changes(old_snap, new_snap)
                    cache.save_run(new_snap, new_dossier)
                    _adopt_run({"snapshot": new_snap, "dossier_md": new_dossier}, "live")  # keeps advisor + chat
                    adv = _advisor(profile, focus)
                    if not adv.history:  # new session: give it what it knew before the changes
                        adv.send(context_primer(old_dossier, old_report))
                    st.write(f"Asking {settings.ai_provider} to continue from its last plan…")
                    st.session_state.ai_report = adv.send(update_prompt(new_dossier, changes))
                    st.session_state.ai_model = adv.model_used
                    cache.update_latest_report(st.session_state.ai_report, adv.model_used,
                                               settings.league_id, settings.team_id)
                    st.session_state.chat.append({"role": "user", "content": "**Update AI**: " + (
                        "; ".join(changes) if changes else "no roster changes detected; refreshed data")})
                    st.session_state.chat.append({"role": "assistant",
                                                  "content": "Updated the game plan above with these changes."})
                    status.update(label="AI updated", state="complete", expanded=False)
                    updated = True
                except EspnError as exc:
                    status.update(label=f"ESPN error: {exc}", state="error")
                except Exception as exc:
                    status.update(label=f"Update failed: {exc}", state="error")
            if updated:  # on failure, leave the status box up so the error stays visible
                st.rerun()


# ---------------------------------------------------------------- Actions tab
def _refresh_from_espn(label: str) -> bool:
    with st.status(label, expanded=False) as stt:
        try:
            st.session_state.auth = sync_from_firefox(settings)
            fresh, fresh_md = _pull_espn(0)
            cache.save_run(fresh, fresh_md)
            _adopt_run({"snapshot": fresh, "dossier_md": fresh_md, "ai_report": st.session_state.ai_report,
                        "ai_model": st.session_state.ai_model}, "live")
            stt.update(label="Refreshed from ESPN", state="complete")
            return True
        except Exception as exc:
            stt.update(label=f"Refresh failed: {exc}", state="error")
            return False


def _lineup_action(snap_: dict) -> tuple[dict | None, list, str]:
    """Lineup change set to approve: the Recommended-lineup candidate if one is loaded, else the optimizer."""
    src = st.session_state.candidate_src if st.session_state.candidate else "Optimizer"
    target = st.session_state.candidate or lineup.optimize(snap_["roster"], snap_["slot_counts"], profile)
    if lineup.validate(snap_["roster"], target, snap_["slot_counts"]):
        target = lineup.optimize(snap_["roster"], snap_["slot_counts"], profile)
        src = "Optimizer"
    return target, lineup.diff(snap_["roster"], target), src


with tabs[5]:
    if not snap:
        st.caption("Run an analysis first.")
    else:
        lid, tid = settings.league_id, settings.team_id
        log = act.load_log(lid, tid)
        blocked = act.outstanding_ids(log) | espn_writer.players_in(snap.get("pending_raw", []))
        w1, w2, w3 = st.columns([2, 2, 1])
        w1.caption(f"Lineup writes: **{'on' if settings.enable_lineup_writes else 'off'}** · "
                   f"Roster writes (claims, adds, drops): **{'on' if settings.enable_roster_writes else 'off'}** "
                   "(Configuration tab)")
        w2.caption("Every move is one approval, re-checks ESPN's pending queue right before sending, and refuses "
                   "anything touching a player already in a pending move. Drops can't be undone.")
        if w3.button("Refresh from ESPN", width="stretch"):
            if _refresh_from_espn("Refreshing…"):
                st.rerun()
        for line in st.session_state.get("approve_all_report", []) or []:
            (st.success if line.startswith("✅") else st.error)(line)
        if snap["meta"].get("mode") == "next":
            st.warning("This is an upcoming-week snapshot. ESPN only accepts moves for the current week: switch the "
                       "sidebar to This week and refresh.")
        for n in snap.get("action_notes", []) or []:
            st.info(n)

        # ---- pending on ESPN + things this dashboard sent that ESPN hasn't settled
        st.subheader("Pending")
        if snap.get("pending_error"):
            st.error(f"Couldn't read your pending moves from ESPN ({snap['pending_error']}). Roster moves are blocked "
                     "until a refresh can read them.")
        live = snap.get("pending_raw", [])
        names = {p["player_id"]: p["name"] for p in snap["roster"] + snap.get("free_agents", []) + snap.get("league_rosters", [])}
        if not live and not [e for e in log if e.get("state") in act.BLOCKING]:
            st.caption("Nothing pending.")
        for r in live:
            items = ", ".join(f"{'+' if it.get('type') == 'ADD' else '−' if it.get('type') == 'DROP' else '↔'} "
                              f"{names.get(it.get('playerId'), 'Player ' + str(it.get('playerId')))}"
                              for it in r.get("items") or [])
            c1, c2 = st.columns([5, 1])
            c1.markdown(f"**{r.get('type', '').replace('_', ' ').title()}** · {r.get('status', '').title()} · {items}"
                        + (f" · bid ${r['bidAmount']}" if r.get("bidAmount") else ""))
            if r.get("type") == "WAIVER" and r.get("id"):
                if c2.button("Cancel claim", key=f"cancel_{r['id']}", disabled=not settings.enable_roster_writes):
                    res = espn_writer.cancel_claim(snap, r["id"], settings)
                    st.session_state.approve_all_report = [("✅ " if res["ok"] else "⛔ ") + f"Cancel: {res['message']}"]
                    if res["ok"]:
                        for e in log:
                            if e.get("espn_id") == r["id"]:
                                act.set_state(lid, tid, e["id"], "cancelled", "Cancelled from the dashboard.")
                        if _refresh_from_espn("Refreshing after cancel…"):
                            st.rerun()
        for e in [e for e in log if e.get("state") in act.BLOCKING and e.get("espn_id") not in {r.get("id") for r in live}]:
            c1, c2 = st.columns([5, 1])
            c1.markdown(f"**{act.describe(e)}** · _{e['state']}_ · sent {e['at'].replace('T', ' ')} · {e.get('message', '')}")
            if c2.button("Mark resolved", key=f"resolve_{e['id']}",
                         help="Only once you've checked ESPN: this unblocks the players for new moves."):
                act.set_state(lid, tid, e["id"], "failed", "Cleared by hand after checking ESPN.")
                st.rerun()

        # ---- proposed moves
        st.subheader("Proposed moves")
        a1, a2 = st.columns([1, 3])
        if a1.button("Ask AI for moves", type="primary", disabled=not settings.ai_key_present()):
            try:
                with st.spinner(f"Asking {settings.ai_provider} to turn the plan into moves…"):
                    raw, summary = propose_actions(_advisor(profile, focus), snap, st.session_state.ai_report,
                                                   sorted(names.get(i, str(i)) for i in blocked))
                st.session_state.proposed_actions = act.validate_proposals(snap, raw, blocked)
                st.session_state.proposed_summary = summary or ("No moves: stand pat." if not raw else "")
            except Exception as exc:
                st.error(f"AI request failed: {exc}")
        a2.caption("The AI reads its latest game plan and your current roster, waivers and pending moves. Use "
                   "**Generate game plan** or **Update AI** first so the plan is current.")
        if st.session_state.get("proposed_summary"):
            st.info(st.session_state.proposed_summary)

        roster_actions = [a for a in st.session_state.get("proposed_actions", []) if not a.get("invalid")]
        for a in [a for a in st.session_state.get("proposed_actions", []) if a.get("invalid")]:
            st.caption("Skipped AI suggestion: " + " ".join(a["problems"]) + (f" ({a['reason']})" if a.get("reason") else ""))

        def _run_roster(action):
            res = espn_writer.submit_roster(snap, action, settings, act.outstanding_ids(act.load_log(lid, tid)))
            act.record(lid, tid, snap, action, res)
            return res

        ready, held = [], []
        for i, a in enumerate(roster_actions):
            problems = list(a.get("problems", [])) + espn_writer.roster_preflight(
                snap, a, settings, None if snap.get("pending_error") else snap.get("pending_raw", []),
                act.outstanding_ids(act.load_log(lid, tid)))
            with st.container(border=True):
                proj = ""
                if a.get("proj_add") is not None or a.get("proj_drop") is not None:
                    proj = (f" · proj {a['proj_add'] if a.get('proj_add') is not None else '-'} in vs "
                            f"{a['proj_drop'] if a.get('proj_drop') is not None else '-'} out")
                st.markdown(f"**{act.describe(a)}**{proj}")
                if a.get("reason"):
                    st.caption(a["reason"])
                with st.expander("Exact request"):
                    pl = espn_writer.build_roster_payload(snap, a, settings)
                    st.json(dict(pl, memberId=mask(pl["memberId"])))
                if problems:
                    st.warning("Can't send yet:\n\n- " + "\n- ".join(dict.fromkeys(problems)))
                (held if problems else ready).append(a)
                if st.button("Approve", key=f"approve_{i}", type="primary", disabled=bool(problems)):
                    res = _run_roster(a)
                    st.session_state.approve_all_report = [("✅ " if res.get("ok") else "⛔ ") +
                                                           f"{act.describe(a)}: {res.get('message', '')}"]
                    st.session_state.proposed_actions = [x for x in st.session_state.proposed_actions if x is not a]
                    if res.get("ok") and a["kind"] != "claim":
                        _refresh_from_espn("Roster changed: refreshing…")
                    st.rerun()

        # lineup as one more approvable action
        target, lmoves, lsrc = _lineup_action(snap)
        with st.container(border=True):
            if not lmoves:
                st.markdown(f"**Lineup** · already matches the {lsrc.lower()} recommendation.")
            else:
                st.markdown(f"**Lineup** · {len(lmoves)} change(s) from {lsrc}: " + "; ".join(
                    f"{m['name']} {m['from']}→{m['to']}" for m in lmoves))
                lprob = espn_writer.preflight(snap, lmoves, settings)
                if lprob:
                    st.warning("Can't send yet:\n\n- " + "\n- ".join(lprob))
                if st.button("Approve lineup", key="approve_lineup", disabled=bool(lprob)):
                    res = espn_writer.submit(snap, lmoves, settings)
                    st.session_state.approve_all_report = [("✅ " if res.get("ok") else "⛔ ") + "Lineup: " +
                                                           (res.get("message") or "; ".join(res.get("problems", [])))]
                    if res.get("ok"):
                        _refresh_from_espn("Lineup changed: refreshing…")
                    st.rerun()

        # approve everything in order: roster moves, refresh, then the lineup on the fresh roster
        if ready or lmoves:
            st.markdown("---")
            sure = st.checkbox(f"Approve all: send the {len(ready)} ready move(s) above, refresh, then set the lineup. "
                               "I understand drops can't be undone."
                               + (f" ({len(held)} flagged move(s) will be skipped.)" if held else ""))
            if st.button("Approve all", type="primary", disabled=not sure):
                out_msgs = [f"⛔ Skipped (flagged): {act.describe(a)}" for a in held]
                for a in list(ready):
                    res = _run_roster(a)
                    out_msgs.append(("✅ " if res.get("ok") else "⛔ ") + f"{act.describe(a)}: {res.get('message', '')}")
                st.session_state.proposed_actions = held
                if any(a["kind"] != "claim" for a in ready):
                    _refresh_from_espn("Roster changed: refreshing…")
                fresh = st.session_state.snapshot
                _, fmoves, fsrc = _lineup_action(fresh)
                if fmoves:
                    res = espn_writer.submit(fresh, fmoves, settings)
                    out_msgs.append(("✅ " if res.get("ok") else "⛔ ") + "Lineup: " +
                                    (res.get("message") or "; ".join(res.get("problems", []))))
                st.session_state.approve_all_report = out_msgs
                st.rerun()

        # ---- history
        if log:
            with st.expander(f"History ({len(log)})"):
                st.dataframe(pd.DataFrame([{"Sent": e["at"].replace("T", " "), "Week": e["week"], "Move": act.describe(e),
                                            "State": e["state"], "ESPN": e.get("espn_status") or "",
                                            "Note": e.get("message", "")} for e in reversed(log)]),
                             hide_index=True, width="stretch")


# ---------------------------------------------------------------- Export tab
with tabs[6]:
    if not snap:
        st.caption("Run an analysis first.")
    else:
        stamp = f"wk{snap['meta']['week']}_{datetime.now():%Y%m%d_%H%M}"
        rec_moves = st.session_state.get("export_moves") or None
        c1, c2, c3, c4 = st.columns(4)
        try:  # a Word-build failure must not take down the other tabs (they render in the same pass)
            docx_bytes = build_docx(snap, st.session_state.ai_report, st.session_state.ai_model, rec_moves)
        except Exception as exc:
            docx_bytes = None
            c1.error(f"Word export failed: {type(exc).__name__}: {exc}")
        if docx_bytes:
            c1.download_button("Word report (.docx)", docx_bytes,
                               file_name=f"ffb_gameplan_{stamp}.docx", type="primary", width="stretch",
                               mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        c2.download_button("Dossier (.md)", st.session_state.dossier, file_name=f"fantasy_status_{stamp}.md",
                           width="stretch")
        c3.download_button("AI report (.md)", st.session_state.ai_report or "No AI report in this run.",
                           file_name=f"fantasy_recommendations_{stamp}.md", width="stretch",
                           disabled=not st.session_state.ai_report)
        c4.download_button("Raw snapshot (.json)", json.dumps(snap, indent=1, default=str),
                           file_name=f"snapshot_{stamp}.json", width="stretch")
        st.caption(f"Every run is also saved to `{data_dir()}` (last {cache.KEEP_RUNS} kept).")
        with st.expander("Dossier preview"):
            st.markdown(st.session_state.dossier)


# ---------------------------------------------------------------- Configuration tab
with tabs[7]:
    st.caption(f"Settings are stored in `{ENV_PATH}`. Secret fields are never displayed; leave them blank to keep the "
               "current value.")
    with st.container(border=True):
        st.markdown("**Find my league & team**")
        st.caption("Reads fantasy.espn.com URLs from Firefox history, then confirms with ESPN which team your "
                   "SWID owns. Nothing is saved until you click Use.")
        if st.button("Detect from Firefox"):
            with st.spinner("Reading Firefox history and checking with ESPN…"):
                sync_from_firefox(settings)
                cands = espn_leagues_from_history(settings.firefox_profile_path)
                st.session_state.discovered = discover_my_teams(settings, cands) if cands else []
            if not cands:
                st.warning("No fantasy.espn.com league URLs in Firefox history. Open your league once in Firefox, "
                           "then retry.")
        found = [d for d in st.session_state.get("discovered", []) if "team_id" in d]
        for d in st.session_state.get("discovered", []):
            if "error" in d:
                st.caption(f"League {d['league_id']}: {d['error']}")
        if found:
            pick = st.selectbox("Leagues where you own a team", found,
                                format_func=lambda d: f"{d['league_name'] or 'League'} ({d['league_id']}) · "
                                                      f"{d['team_name']} (team {d['team_id']}) · {d['season']}")
            if st.button("Use this league & team", type="primary"):
                update_env_file({"ESPN_LEAGUE_ID": str(pick["league_id"]), "ESPN_TEAM_ID": str(pick["team_id"]),
                                 "SEASON_YEAR": str(pick["season"])})
                st.session_state.discovered = []
                st.success("Saved to .env.")
                st.rerun()

    with st.form("env_form"):
        updates = {}
        espn_keys = {"ESPN_LEAGUE_ID", "ESPN_TEAM_ID", "SEASON_YEAR", "ESPN_SWID", "ESPN_S2",
                     "FIREFOX_AUTO_SYNC", "FIREFOX_PROFILE_PATH"}
        safety_keys = {"ENABLE_LINEUP_WRITES", "ENABLE_ROSTER_WRITES", "LAN_ACCESS", "FFB_DATA_DIR"}
        groups = {"ESPN": [f for f in ENV_SCHEMA if f[0] in espn_keys],
                  "AI providers & intel": [f for f in ENV_SCHEMA if f[0] not in espn_keys | safety_keys],
                  "Safety & storage": [f for f in ENV_SCHEMA if f[0] in safety_keys]}
        for gname, fields in groups.items():
            st.markdown(f"**{gname}**")
            cols = st.columns(2)
            for i, (key, default, secret, help_text) in enumerate(fields):
                col = cols[i % 2]
                live = {"ESPN_LEAGUE_ID": settings.league_id, "ESPN_TEAM_ID": settings.team_id,
                        "SEASON_YEAR": str(settings.season), "FIREFOX_PROFILE_PATH": settings.firefox_profile_path,
                        "GEMINI_MODEL": settings.gemini_model, "GEMINI_FALLBACK_MODEL": settings.gemini_fallback_model,
                        "ANTHROPIC_MODEL": settings.anthropic_model, "OPENAI_MODEL": settings.openai_model,
                        "OPENAI_BASE_URL": settings.openai_base_url}.get(key, default)
                if key == "AI_PROVIDER":
                    opts = ["gemini", "anthropic", "openai"]
                    val = col.selectbox(key, opts, index=opts.index(settings.ai_provider)
                                        if settings.ai_provider in opts else 0, help=help_text)
                elif key in ("FIREFOX_AUTO_SYNC", "ENABLE_LINEUP_WRITES", "ENABLE_ROSTER_WRITES", "LAN_ACCESS",
                             "SLEEPER_INTEL", "AI_WEB_SEARCH"):
                    cur = {"FIREFOX_AUTO_SYNC": settings.firefox_auto_sync, "LAN_ACCESS": settings.lan_access,
                           "ENABLE_LINEUP_WRITES": settings.enable_lineup_writes,
                           "ENABLE_ROSTER_WRITES": settings.enable_roster_writes,
                           "SLEEPER_INTEL": settings.sleeper_intel, "AI_WEB_SEARCH": settings.ai_web_search}[key]
                    val = "true" if col.checkbox(key, value=cur, help=help_text) else "false"
                elif secret:
                    present = {"ESPN_SWID": settings.swid, "ESPN_S2": settings.espn_s2,
                               "GEMINI_API_KEY": settings.gemini_api_key, "ANTHROPIC_API_KEY": settings.anthropic_api_key,
                               "OPENAI_API_KEY": settings.openai_api_key}[key]
                    val = col.text_input(key, type="password", help=help_text,
                                         placeholder=f"set · {mask(present)}" if present else "not set")
                    if not val:
                        continue
                else:
                    val = col.text_input(key, value=live, help=help_text)
                updates[key] = val
        if st.form_submit_button("Save to .env", type="primary"):
            update_env_file(updates)
            st.session_state.advisor = None
            st.success("Saved.")
            st.rerun()

    st.markdown("**Checks**")
    b1, b2, b3 = st.columns(3)
    if b1.button("Sync cookies from Firefox now", width="stretch"):
        st.session_state.auth = sync_from_firefox(settings)
        st.info(st.session_state.auth.message)
    if b2.button("Test ESPN connection", width="stretch"):
        try:
            lg, tm = connect(load_settings())
            owners = [o.get("id", "") if isinstance(o, dict) else str(o) for o in tm.owners or []]
            owns = sanitize_cookies("", settings.swid)[1].lower() in {o.lower() for o in owners}
            st.success(f"Connected: {tm.team_name} ({tm.wins}-{tm.losses}), week {lg.current_week}. "
                       f"SWID owns this team: {'yes' if owns else 'NO — writes will be refused'}.")
        except Exception as exc:
            st.error(str(exc))
    if b3.button("Test AI provider", width="stretch"):
        try:
            adv = Advisor(load_settings(), "floor", [])
            reply = adv.send("Reply with exactly: OK")
            st.success(f"{adv.model_used}: {reply.strip()[:80]}")
        except Exception as exc:
            st.error(str(exc))
    st.caption(f"Firefox cookie DB: `{find_cookie_db(settings.firefox_profile_path) or 'not found'}` · "
               f"Data dir: `{data_dir()}`")
    if settings.lan_access:
        urls = " · ".join(f"`http://{ip}:8501`" for ip in lan_ips()) or "no network address found"
        st.caption(f"Network access is on (takes effect when launch.py starts). Other devices: {urls}")
    with st.expander("Clear cached runs"):
        st.caption("Deletes every saved run and the markdown reports for this install (all leagues/teams). "
                   "Your .env is not touched. Other clones of the app keep their own history.")
        if st.checkbox("Yes, delete this install's history"):
            if st.button("Delete history", type="primary"):
                removed = cache.clear_all()
                for k in ("snapshot", "dossier", "ai_report", "ai_model", "candidate", "write_result"):
                    st.session_state[k] = None if k in ("snapshot", "candidate", "write_result") else ""
                st.success(f"Removed {removed} file(s).")
                st.rerun()
