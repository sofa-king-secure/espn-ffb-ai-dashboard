# ESPN FFB AI Analyzer

Local Streamlit dashboard for ESPN Fantasy Football: matchup/spread board, lineup vs bench with injury flags,
pending-moves banner, waiver explorer, AI strategy chat (Gemini / Claude / OpenAI-compatible), Word export,
and optional one-click lineup apply to ESPN.

## Layout
```
app.py                 Streamlit UI
launch.py              cross-platform launcher
ffb_cli.py             headless run (Task Scheduler / launchd)
core/config.py         .env load/save, per-OS data dir
core/auth.py           Firefox cookie sync (WAL-aware), cookie sanitizing
core/espn_client.py    ESPN reads: matchup, roster, pending moves, waiver wire
core/lineup.py         exact optimizer, validator, diff
core/espn_writer.py    lineup POST, preflight guards, read-back verification
core/ai_advisor.py     provider-agnostic AI chat + JSON lineup requests
core/dossier.py        markdown dossier
core/report_docx.py    Word export
core/cache.py          run history / cached mode
```

## Install — Windows (PowerShell)
```powershell
git clone https://github.com/sofa-king-secure/espn-ffb-ai-dashboard.git
cd espn-ffb-ai-dashboard
py -3.12 -m venv .venv      # any Python 3.11+ works; `py -0` lists what's installed
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python launch.py
```
If `Activate.ps1` is blocked by execution policy: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

## Install — macOS (Terminal)
```bash
git clone https://github.com/sofa-king-secure/espn-ffb-ai-dashboard.git
cd espn-ffb-ai-dashboard
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python launch.py
```

No git? Use **Code → Download ZIP** on GitHub, extract it, and run the same steps from inside the
extracted `espn-ffb-ai-dashboard-main` folder (skip the `git clone` line).

Opens http://localhost:8501 (bound to 127.0.0.1 only). `python -m streamlit run app.py` also works.

Data (run history, `fantasy_status.md`, `fantasy_recommendations.md`) lives in a per-install folder under
`%LOCALAPPDATA%\FFBDashboard\` on Windows and `~/Library/Application Support/FFBDashboard/` on macOS, so a
fresh clone always starts empty, and only runs for the currently configured league/team are shown. The exact path is shown at the bottom of the Configuration tab, which also
has **Clear cached runs**.

## First run
Open the **Configuration** tab. With Firefox logged in to ESPN, **Detect from Firefox** fills in your
league, team, and season; cookies sync automatically. Add an AI key for your chosen provider, save, then
press **Run analysis**.

## Updating
```bash
git pull
python -m pip install -r requirements.txt
```
Your `.env` and run history are untouched: `.env` is git-ignored and history lives outside the repo, keyed to the install folder (moving the folder starts a fresh history).

## Data sources for the AI
Every run pulls ESPN (roster, projections, matchup, waivers, pending moves). Two optional layers add context:

**Sleeper intel** (`SLEEPER_INTEL`, on by default, free, no key): injury status and body part, practice
participation, depth-chart order, and the most added/dropped players across Sleeper in the last 24 hours. It's
matched to your ESPN roster by player ID, flags ESPN/Sleeper disagreements, and shows in the lineup tables,
the Waiver wire tab, and the AI's dossier. The ~5MB player index is cached and refreshed at most every 20 hours,
per Sleeper's API guidelines. Trending data courtesy of Sleeper.

**AI web search** (`AI_WEB_SEARCH`, off by default): lets Gemini (Google Search grounding) or Claude (web
search tool) check breaking injury, practice and inactive news before recommending a move, and cite the source.
Each search adds cost and a few seconds per answer. Not available for the OpenAI-compatible provider.

## Start/sit confidence
The **Confidence** tab compares each starter against every player you could field this week: your bench,
free agents, waivers, and other teams' rosters (trade). Each alternative gets the probability he outscores your
starter, with every data point behind it: projection, injury and practice status, depth chart, opponent
(`@DET` = away), kickoff, season average, last three weeks actual vs projected, and ESPN's opponent rank.

How it works: each player's points are modeled as a range centered on ESPN's projection (cut for injury and
practice status), with a spread measured from your league's own history of projected vs. actual points. Every live
run logs its predictions (frozen at kickoff); once games are played, the next run grades them, and
**Model and calibration** shows how often 60/70/80/90% calls actually came true. The same numbers go to the AI as
section 8 of the dossier.

**Close calls don't flip on refresh.** When the model has a starter and an alternative within 40–60%, a fixed
tiebreak decides: a projection edge of 1+ point (or 10%) first, then health, then depth chart (only when
Sleeper lists both players; a missing listing is never counted against anyone), then your current lineup. Each slot gets one decision (the
weakest starter picks first; no player is used twice; players already kicked off are left out). The AI follows
those decisions, and each new game plan sees the previous one for the same week and must keep its calls unless
something actually changed (injury or practice news, depth chart, lineup lock, sourced news, or your risk/focus
settings), saying what changed when it reverses one. The statistical probabilities themselves are unchanged.

**Schedule and availability.** Every run adds each player's next four opponents with ESPN's rank of that
defense against his position (1 = allows the fewest points, 32 = the most; the direction is checked against ESPN's
own points-allowed numbers each run), plus games played vs. team games and a flag for players just back from
injury. These appear in the Confidence and Waiver wire tabs and in dossier section 9. Before recommending any
add, drop or trade, the AI must weigh the schedule ahead, separate missed-time from poor play, and name the
alternative. It only recommends moves that are real improvements: "Stand pat" is a valid answer, optionally with
up to two players to watch and what would have to change.

## Head-to-head and Update AI
The **Lineup** tab shows the model's head-to-head: each of your starters against your opponent's starter in the
same slot type, the chance you win each slot, and a whole-team win probability (pregame view; the scoreboard has
the live score once games start). The AI gets it as dossier section 10.

On the **AI strategy** tab, **Update AI** is for after you've acted on the plan: it re-pulls your team from ESPN,
lists what changed (adds, drops, lineup moves, new pending claims), and has the AI continue from its last plan in
the same conversation, marking what's done and re-checking what the changes affect.

## Actions: approve AI moves
The **Actions** tab turns the AI's plan into concrete ESPN moves you approve: waiver claims, free-agent
add/drops, drops, and the lineup. Turn on `ENABLE_ROSTER_WRITES` (claims/adds/drops) and
`ENABLE_LINEUP_WRITES` (lineup) in Configuration; both are off by default.

- **Ask AI for moves** reads the latest game plan, roster, waiver pool and pending moves and proposes moves
  (or none). Every player ID it names is checked against ESPN's data before anything can be sent.
- **Approve** sends one move; **Approve all** sends every unflagged move, refreshes, then sets the lineup on
  the updated roster. Flagged moves are skipped and stay on screen.
- **No duplicates.** Right before each send the app re-reads ESPN's pending queue and transaction log and
  refuses any move touching a player already in a pending claim or trade. Moves it sent are tracked until ESPN
  shows them processed, failed or cancelled; anything ESPN hasn't confirmed keeps blocking those players until
  you check ESPN and clear it.
- **Cancel claim** withdraws a pending waiver claim. Drops can't be undone, and the app refuses to drop a player
  whose game has started.

Trades aren't supported yet. ESPN's write endpoint is unofficial and can change without notice.

## Access from other devices
Off by default: the app listens on 127.0.0.1 only. To reach it from another computer on your private network
or over VPN, check **LAN_ACCESS** in Configuration, save, and restart `python launch.py`. The launcher prints
the address to use (e.g. `http://192.168.1.20:8501`), as does the bottom of the Configuration tab.

There is no login: anyone who can reach the port can use every tab, including Configuration and Shut down.
Keep it to trusted networks. On Windows, allow Python through the firewall for **Private** networks only.
Only `launch.py` applies this setting; `python -m streamlit run app.py` stays local-only.

## Shutting down
Use **Shut down app** at the bottom of the sidebar, or press `Ctrl+C` in the terminal that launched it.
Closing the browser tab alone leaves the local server running.

## Lineup writes
Off by default. To enable: Configuration → check `ENABLE_LINEUP_WRITES` → Save. Then Recommended lineup →
pick a source → review the exact payload → confirm → Apply. Guards: snapshot must be < 20 min old, your SWID
must own the team, locked/IR players are never moved, and every write is read back and verified.
ESPN's write endpoint is unofficial and can change without notice.
