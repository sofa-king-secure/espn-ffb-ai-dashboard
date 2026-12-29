"""
Provider-agnostic AI advisor: Gemini (google-genai), Anthropic, or any
OpenAI-compatible endpoint (OpenAI, Ollama, LM Studio, vLLM...).

Gemini notes:
  * automatic_function_calling is disabled (TechSpec rule 4).
  * Temperature is NOT set for gemini-3* models. Google's Gemini 3 guide says
    values below the 1.0 default can cause looping/degraded reasoning; the
    original script's temperature=0.2 is only applied to older models.
  * The google-genai Chat object is kept alive in the session so Gemini 3
    thought signatures carry across follow-up turns.
"""
from __future__ import annotations

import json
import re

from .config import Settings
from .dossier import lineup_table_for_ai

RISK_TEXT = {
    "floor": ("CONSERVATIVE / HIGH FLOOR: prioritize guaranteed volume and snap share, "
              "protect a projected lead, avoid questionable players without a safe pivot."),
    "ceiling": ("AGGRESSIVE / HIGH CEILING: chase upside -- deep targets, boom-or-bust flex plays, "
                "players in likely shootouts. Accept variance, especially as an underdog."),
}
FOCUS_TEXT = {
    "current_week": "Prioritize waiver adds that fill a need THIS week.",
    "stashes": "Prioritize long-term handcuffs and post-week stashes.",
    "faab": "Conserve FAAB / waiver budget; justify any bid and suggest amounts conservatively.",
}


def system_prompt(profile: str, focus: list[str], web_search: bool = False) -> str:
    lines = [
        "You are an elite fantasy football co-manager and quantitative analyst for an ESPN league.",
        "Ground every recommendation in the dossier data. If the data doesn't show something "
        "(targets, snap share, practice reports), say so instead of inventing it.",
        f"Risk profile: {RISK_TEXT.get(profile, RISK_TEXT['floor'])}",
    ]
    lines += [FOCUS_TEXT[f] for f in focus if f in FOCUS_TEXT]
    lines += [
        "Section 7 of the dossier (when present) is external data from Sleeper: injury status, practice "
        "participation, depth-chart order, and league-wide add/drop trends. Where ESPN and Sleeper disagree, "
        "say so and favor the more recent practice information.",
        "Depth charts are incomplete: a blank Depth means Sleeper has no listing for that player (common for "
        "rookies, recent promotions, kickers and D/ST). That is unknown data, NOT evidence of a backup role; never "
        "describe a player as 'not on the depth chart' or penalize him for it. WR depth is listed by spot: LWR1, "
        "RWR1 and SWR1 are all starters, while 2 or higher is a backup at that spot. Judge role from projection, "
        "recent usage (last 3), GP and % rostered first; use depth only when it is listed.",
        "Section 8 (when present) gives statistical start/sit probabilities against every obtainable player. "
        "Use them as the quantitative baseline: when you recommend against the model, say why (news, role, "
        "game script) and how confident you are.",
        "Before recommending ANY add, drop or trade, run this check and show it: "
        "(1) schedule: use section 9 and the 'Next 4' columns, not just this week's opponent; a good player facing "
        "a run of rank 1-10 defenses is a weaker add, a run of 23-32 a stronger one. "
        "(2) role vs. results: use GP (games played / team games) and 'Returned'; a low season average caused by "
        "missed games, or a big game right after returning, is not a reason to drop; a single spike from a "
        "depth-chart backup is not a reason to add. "
        "(3) alternatives: name the next-best drop candidate on my bench and the next-best add at that position, "
        "with their schedules. Weigh all of this through my risk profile; do not switch to risk-averse unless my "
        "profile is Floor. Use draft capital, target share, snap share or air yards only if you found them "
        "through web search and cite the source; never estimate them.",
        "Section 10 (when present) is the model's head-to-head: my starters vs. my opponent's slot by slot and a "
        "team win probability. Use it for the game script (a big favorite protects floor, an underdog needs "
        "ceiling) and to spot the slots where a change matters most.",
        "CLOSE CALLS in section 8 are coin flips already settled by a fixed tiebreak (projection edge of 1+ point "
        "or 10%, then health, then depth chart only when both players are listed, then current lineup). Follow "
        "each verdict and label it a close call. Override one only for new information the dossier doesn't "
        "contain, and name that information. Projection is already the first step, so don't re-decide on it.",
    ]
    if web_search:
        lines.append("You can search the web. Before recommending a start, sit, add or drop, check the latest "
                     "injury, practice and inactive news for the players involved, plus role news (depth chart, "
                     "snap share, target share) and anything about their upcoming opponents, and name the source "
                     "and date of anything that changes the call.")
    return "\n".join(lines)


def gameplan_prompt(dossier_md: str, previous: str = "", previous_at: str = "") -> str:
    prior = ""
    if previous:
        prior = f"""

---
YOUR PREVIOUS GAME PLAN FOR THIS SAME WEEK (generated {previous_at or 'earlier'}):

{previous}
---
Consistency rule: keep every start/sit and waiver call from the previous plan unless something has actually
changed since then: an injury or practice update, a depth-chart move, a lineup lock, sourced news, a
close-call verdict in section 8 that now points the other way, or a change in my risk profile or focus settings. For each call you reverse, add a line
"Changed: <call> because <what changed>". Do not reverse a call because a projection moved slightly."""
    return f"""{dossier_md}{prior}

Based on the preceding dossier, produce this week's gameplan:

### 1. Matchup game script
Use the spread: if favored, protect the floor; if underdog, name the ceiling plays. Address pending trades/claims first and how they change the roster.

### 2. Start/sit decisions
Validate each starting slot against bench alternatives. Call out FLEX dilemmas. For every Q/D/O/IR player give an explicit pivot.

### 3. Waiver targets with exact drop pairs
From the % Add movers, separate real role changes from noise. Recommend a move only if it is a real
improvement for my team; zero moves is a valid and often correct answer, and I refresh this many times a
week, so never invent a move to have something to say. For each recommended move give the exact drop and:
- **Bottom line:** one bold sentence with the risk call.
- **Case for the add:** role, schedule ahead (section 9), recent usage.
- **Flaw / risk:** what could make it fail, and what the drop could still offer (GP, return from injury, schedule).
- **Alternative:** the next-best add or a different drop, and why it ranks lower.
If nothing clears the bar, say **Stand pat** and why. You may then list up to 2 players to WATCH (no action
now), each with the specific change that would turn them into a real move (an injury, a depth-chart change,
a schedule turn).

### 4. Depth and stashes
Bench balance, handcuffs, upcoming bye-week holes, one stash worth holding."""


class Advisor:
    def __init__(self, settings: Settings, profile: str, focus: list[str]):
        self.settings = settings
        self.provider = settings.ai_provider
        self.web_search = settings.ai_web_search and settings.ai_provider in ("gemini", "anthropic")
        self.system = system_prompt(profile, focus, self.web_search)
        self.history: list[dict] = []   # [{"role": "user"|"assistant", "content": str}]
        self.model_used = ""
        self._gemini_chat = None
        self._gemini_client = None  # must outlive the chat: Client.__del__ closes the HTTP session

    # -------------------------------------------------------------- public
    def send(self, text: str) -> str:
        if self.provider == "gemini":
            reply = self._gemini_send(text)
        elif self.provider == "anthropic":
            reply = self._anthropic(self.history + [{"role": "user", "content": text}])
        elif self.provider == "openai":
            reply = self._openai(self.history + [{"role": "user", "content": text}])
        else:
            raise ValueError(f"Unknown AI_PROVIDER '{self.provider}'")
        self.history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
        return reply

    def one_shot(self, text: str) -> str:
        """Stateless call that does not touch the chat history."""
        tmp = Advisor(self.settings, "floor", [])
        tmp.system = self.system
        tmp.web_search = False  # structured/JSON requests stay fast, cheap and parseable
        return tmp.send(text)

    # -------------------------------------------------------------- gemini
    def _gemini_config(self, model: str):
        from google.genai import types
        kwargs = dict(
            system_instruction=self.system,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        if not model.startswith("gemini-3"):
            kwargs["temperature"] = 0.2
        if self.web_search:  # Google Search grounding: a built-in tool, unaffected by the AFC setting
            kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
        return types.GenerateContentConfig(**kwargs)

    def _gemini_send(self, text: str) -> str:
        from google import genai
        if not self.settings.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is empty.")
        if self._gemini_client is None:
            self._gemini_client = genai.Client(api_key=self.settings.gemini_api_key)
        client = self._gemini_client
        models = [self.settings.gemini_model]
        if self.settings.gemini_fallback_model and self._gemini_chat is None:
            models.append(self.settings.gemini_fallback_model)
        errors = []
        for model in models:
            try:
                if self._gemini_chat is None or self.model_used != model:
                    # Rebuilt chats get the conversation so far, so an error or a model
                    # fallback never silently drops the dossier context.
                    from google.genai import types
                    history = [types.Content(role="user" if m["role"] == "user" else "model",
                                             parts=[types.Part(text=m["content"])]) for m in self.history]
                    self._gemini_chat = client.chats.create(model=model, config=self._gemini_config(model),
                                                            history=history)
                    self.model_used = model
                return self._gemini_chat.send_message(text).text or ""
            except Exception as exc:
                errors.append(f"{model}: {exc}")
                self._gemini_chat = None
                self._gemini_client = None  # start clean on the next attempt
        raise RuntimeError(" | ".join(errors))

    # -------------------------------------------------------------- anthropic
    def _anthropic(self, messages: list[dict]) -> str:
        import anthropic
        if not self.settings.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is empty.")
        client = anthropic.Anthropic(api_key=self.settings.anthropic_api_key)
        extra = {"tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}]} if self.web_search else {}
        resp = client.messages.create(model=self.settings.anthropic_model, max_tokens=8000,
                                      system=self.system, messages=messages, **extra)
        self.model_used = self.settings.anthropic_model
        return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")

    # -------------------------------------------------------------- openai-compatible
    def _openai(self, messages: list[dict]) -> str:
        from openai import OpenAI
        client = OpenAI(api_key=self.settings.openai_api_key or "not-needed",
                        base_url=self.settings.openai_base_url or None)
        resp = client.chat.completions.create(
            model=self.settings.openai_model,
            messages=[{"role": "system", "content": self.system}] + messages)
        self.model_used = self.settings.openai_model
        return resp.choices[0].message.content or ""


def update_prompt(dossier_md: str, changes: list[str]) -> str:
    """Continue the conversation after the manager acted on the plan."""
    done = "\n".join(f"- {c}" for c in changes) if changes else (
        "- No roster, lineup or pending-move changes detected on ESPN. Treat this as a data refresh "
        "(projections, injuries, practice reports, news may have moved).")
    return f"""UPDATE: I acted on your plan (some or all of it). Changes on my ESPN team since your last plan:
{done}

Refreshed dossier:

{dossier_md}

Continue from your previous plan instead of starting over:
- Mark which of your recommendations are now DONE and whether they landed as intended (a waiver claim
  still pending counts as in progress, not done).
- Re-check what these changes affect: lineup slots, the next drop candidate, bye-week coverage, handcuffs.
- Keep every other call unless the refreshed data shows a real change (same consistency rule as before);
  for each reversal add "Changed: <call> because <what changed>".
- Flag anything new: injuries, practice reports, pending moves, empty or locked lineup slots.
- Don't invent moves to fill space; "Stand pat" is a valid answer.
Write the full updated game plan in the same four sections."""


def propose_actions(advisor: Advisor, snap: dict, gameplan: str, blocked: list[str]) -> tuple[list[dict], str]:
    """Ask the model to turn its plan into concrete roster moves. Returns (raw proposals, summary)."""
    roster = "\n".join(
        f"{p['player_id']} | {p['name']} | {p['pos']} | {p['pro_team']} {p.get('opponent', '')} {p.get('kickoff', '')} | "
        f"slot {p['slot']} | proj {p['projected']} | {p['status'] or 'OK'} | {'LOCKED' if p.get('locked') else 'movable'}"
        for p in snap["roster"])
    by_pos: dict = {}
    for f in snap.get("free_agents", []):
        by_pos.setdefault(f["pos"], []).append(f)
    named = {f["player_id"] for f in snap.get("free_agents", []) if f["name"] and f["name"] in (gameplan or "")}
    pool_rows = []
    for pos, rows in by_pos.items():
        top = sorted(rows, key=lambda f: -f["projected"])[:12]
        top += [f for f in rows if f["player_id"] in named and f not in top]
        for f in top:
            pool_rows.append(f"{f['player_id']} | {f['name']} | {f['pos']} | {f['pro_team']} {f.get('opponent', '')} "
                             f"{f.get('kickoff', '')} | proj {f['projected']} | {f['status'] or 'OK'} | "
                             f"{'WAIVERS' if f.get('on_waivers') else 'FREE AGENT'} | {f['pct_owned']}% rost")
    faab = snap.get("faab") or {}
    budget = (f"FAAB league: budget {faab.get('budget')}, spent {faab.get('spent')}. Include a whole-dollar bid on claims."
              if faab.get("using") else "Not a FAAB league: claims use waiver priority; leave bid null.")
    prompt = f"""Turn your game plan into concrete ESPN roster moves I can approve one by one.

YOUR GAME PLAN:
{gameplan or '(no game plan yet; use the data below)'}

MY ROSTER (player_id | name | pos | game | slot | proj | status | lock):
{roster}

AVAILABLE (player_id | name | pos | game | proj | status | pool | % rostered):
{chr(10).join(pool_rows)}

{budget}
PLAYERS ALREADY IN A PENDING MOVE (never touch these): {', '.join(blocked) or 'none'}

Rules: only moves that are real improvements; an empty list is a valid answer. One player added per move,
with the exact player to drop if my roster needs room. Never drop a LOCKED player. Use only player_ids
listed above. Lineup changes are handled separately; don't include them.

Respond with JSON only, no markdown fences:
{{"actions": [{{"add_player_id": <int or null>, "drop_player_id": <int or null>, "bid": <int or null>,
"reason": "<one sentence>"}}], "summary": "<one or two sentences>"}}"""
    raw = advisor.one_shot(prompt)
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise ValueError(f"Model did not return JSON: {raw[:300]}")
    data = json.loads(match.group(0))
    return [a for a in data.get("actions", []) if isinstance(a, dict)], str(data.get("summary", ""))


def context_primer(dossier_md: str, gameplan: str = "") -> str:
    plan = f"\n\nThe game plan you already gave me this week:\n\n{gameplan}" if gameplan else ""
    return (f"{dossier_md}{plan}\n\nThis is my current ESPN fantasy dossier. Keep it as context for my "
            "follow-up questions. Reply only with: Ready.")


def recommend_lineup(advisor: Advisor, snap: dict, profile: str) -> tuple[dict, str]:
    """Ask the model for a lineup as JSON. Returns ({player_id: slot_id} for starters, rationale)."""
    prompt = f"""{lineup_table_for_ai(snap)}

Matchup spread for my team: {snap['matchup']['spread']:+.2f} (positive = favored).
Risk profile: {profile}.

Based on the table above, choose my starting lineup. Rules: only use slot ids a player lists as eligible;
respect each slot's capacity exactly; do not move players where locked is True (keep them in current_slot_id);
never start BYE or O/IR players if any eligible alternative exists.

Respond with JSON only, no markdown fences:
{{"lineup": [{{"player_id": <int>, "slot_id": <int>}}], "rationale": "<3-6 sentences>"}}
List only starters."""
    raw = advisor.one_shot(prompt)
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise ValueError(f"Model did not return JSON: {raw[:300]}")
    data = json.loads(match.group(0))
    starters = {int(x["player_id"]): int(x["slot_id"]) for x in data.get("lineup", [])}
    return starters, str(data.get("rationale", ""))
