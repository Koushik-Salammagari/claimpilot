#!/usr/bin/env python3
"""
ClaimPilot - an agent that claims the credit card benefits you're owed.
Powered by Meta Muse Ember (muse-ember-1.0) via the Meta Model API.

Zero dependencies: Python 3.9+ standard library only (pypdf optional, for PDF guides).
Run:  python app.py   then open http://localhost:8000
"""
import base64
import copy
import datetime as dt
import io
import json
import os
import re
import threading
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATIC = ROOT / "static"


# --------------------------------------------------------------------------- config
def load_env():
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
API_KEY = os.environ.get("MODEL_API_KEY", "").strip()
BASE_URL = os.environ.get("MODEL_BASE_URL", "https://api.meta.ai/v1").rstrip("/")
MODEL = os.environ.get("EMBER_MODEL", "muse-ember-1.0")
REASONING = os.environ.get("EMBER_REASONING", "low").strip()
PORT = int(os.environ.get("PORT", "8000"))
FORCE_MOCK = os.environ.get("MOCK", "").lower() in ("1", "true", "yes")

# USD per 1M tokens (Meta Model API list price for muse-ember-1.0)
PRICE_IN, PRICE_CACHED, PRICE_OUT = 0.10, 0.004, 0.50
BUDGET_USD = 10.00

# day offsets from the incident date, used for the simulated clock
SIM_DAYS = {
    "intake": 2, "carrier_request": 2, "carrier_reply": 4, "filed": 5,
    "review1": 14, "rebuttal1": 14, "review2": 21, "rebuttal2": 21,
    "review3": 26, "escalation": 26, "paid": 33,
}

STAGES = [
    ("intake", "Claim received"),
    ("eligibility", "Coverage check"),
    ("carrier", "Airline statement"),
    ("filed", "Claim filed"),
    ("review", "Adjuster review"),
    ("investigate", "Investigation"),
    ("rebuttal", "Push back"),
    ("resolved", "Resolved"),
]

LOCK = threading.RLock()
STATE = {}
GUIDE = {"title": "", "text": ""}
SCENARIO = {}
MOCKS = json.loads((DATA / "mock_responses.json").read_text())
SPEND = {"usd": 0.0}  # total live spend across resets in this process


# --------------------------------------------------------------------------- helpers
def now_iso():
    return dt.datetime.now().strftime("%H:%M:%S")


def sim_date(key):
    base = dt.date.fromisoformat(STATE["claim"]["incident_date"])
    return (base + dt.timedelta(days=SIM_DAYS.get(key, 0))).strftime("%b %d, %Y")


def norm(s):
    s = (s or "").lower()
    s = s.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
    s = s.replace('"', "")
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .,;:'")


def verify_quote(q):
    """True if the quote appears word for word in the guide (ellipses allowed)."""
    g = norm(GUIDE["text"])
    parts = [norm(p) for p in re.split(r"\.\.\.|…", q or "")]
    parts = [p for p in parts if len(p) > 3]
    return bool(parts) and all(p in g for p in parts)


def quotes_in_text(body):
    """Quoted passages in an email that claim to come from the guide (skips quoted document names)."""
    docs = [norm(e["title"] + " " + e["text"]) for e in STATE.get("evidence", [])]
    # also skip text quoted from earlier emails (e.g. the adjuster's own words, or a subject line)
    docs += [norm(m["subject"] + " " + m["body"]) for m in STATE.get("emails", [])]
    text = (body or "").replace('\\"', '"')
    # defined terms quoted inside a longer quote ("Covered Trip") would break quote pairing: unquote them first
    text = re.sub(r'"((?:[A-Z][\w\']*\s?){1,4})"', r"\1", text)
    out = []
    for m in re.findall(r'"([^"]{20,})"', text):
        if any(norm(m) in d for d in docs):
            continue
        out.append(m)
    return out


def extract_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return json.loads(text[start:end + 1])
    raise ValueError("Model did not return JSON: " + text[:300])


def evidence(eid):
    for e in STATE["evidence"]:
        if e["id"] == eid:
            return e
    return None


def set_stage(sid, status, note=None):
    for s in STATE["stages"]:
        if s["id"] == sid:
            s["status"] = status
            if note is not None:
                s["note"] = note


def add_event(stage, title, detail="", kind="info"):
    STATE["events"].append({"t": now_iso(), "stage": stage, "title": title, "detail": detail, "kind": kind})


def add_email(direction, frm, to, subject, body, attachments=None, date_key="", meta=None):
    STATE["emails"].append({
        "id": len(STATE["emails"]) + 1, "direction": direction, "from": frm, "to": to,
        "subject": subject, "body": body, "attachments": attachments or [],
        "date": sim_date(date_key) if date_key else "", "meta": meta or {},
    })


def add_reasoning(card):
    card["t"] = now_iso()
    STATE["reasoning"].append(card)


# --------------------------------------------------------------------------- cost tracking
def record_usage(label, usage, simulated=False):
    pin = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = int(details.get("cached_tokens") or usage.get("cached_tokens") or 0)
    out = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    usd = (pin - cached) * PRICE_IN / 1e6 + cached * PRICE_CACHED / 1e6 + out * PRICE_OUT / 1e6
    with LOCK:
        c = STATE["cost"]
        c["calls"] += 1
        c["input"] += pin
        c["cached"] += cached
        c["output"] += out
        c["usd"] += usd
        STATE["calls"].append({"label": label, "input": pin, "cached": cached, "output": out,
                               "usd": usd, "simulated": simulated, "t": now_iso()})
        if not simulated:
            SPEND["usd"] += usd
            c["session_live_usd"] = SPEND["usd"]


# --------------------------------------------------------------------------- Ember client
class EmberError(Exception):
    pass


def _post(path, body):
    req = urllib.request.Request(
        BASE_URL + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + API_KEY},
    )
    with urllib.request.urlopen(req, timeout=75) as r:
        return json.loads(r.read().decode())


def ember_chat(label, messages, tools=None, max_tokens=2000, json_mode=False):
    body = {"model": MODEL, "messages": messages, "max_completion_tokens": max(max_tokens, 4000)}
    if REASONING:
        body["reasoning_effort"] = REASONING
    if tools:
        body["tools"] = tools
    elif json_mode:
        body["response_format"] = {"type": "json_object"}
    optional = [k for k in ("response_format", "reasoning_effort", "max_completion_tokens") if k in body]
    import time as _t
    t0 = _t.time()
    with LOCK:
        STATE["busy_detail"] = f"Ember call: {label}"
    print(f"[ember] -> {label} ...", flush=True)
    while True:
        try:
            data = _post("/chat/completions", body)
            break
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:400]
            if e.code == 400 and optional:
                body.pop(optional.pop(0), None)  # retry without an optional param
                continue
            raise EmberError(f"Meta Model API HTTP {e.code}: {msg}")
        except Exception as e:  # network, timeout
            raise EmberError(f"Could not reach Meta Model API: {e}")
    record_usage(label, data.get("usage") or {})
    u = data.get("usage") or {}
    print(f"[ember] <- {label} done in {_t.time() - t0:.1f}s "
          f"({u.get('prompt_tokens', '?')} in / {u.get('completion_tokens', '?')} out)", flush=True)
    return data["choices"][0]["message"]


def system_prompt():
    # Stable prefix (rules + full guide) so Ember's prompt cache makes re-reads ~25x cheaper.
    return (
        "You are ClaimPilot, an agent that helps a cardholder collect benefits they are owed under "
        "their credit card's Guide to Benefits.\n"
        "Rules:\n"
        "- Base every conclusion ONLY on the Guide to Benefits below and the case file. Never invent "
        "facts, documents, dates, amounts or clauses.\n"
        "- When you quote the guide, copy the words EXACTLY as written and give the section and page.\n"
        "- Be honest: if the claim truly is not covered, say so.\n"
        "- Write emails in a polite, firm, specific tone, as the cardholder, signed with their name.\n"
        "- Reply with ONE valid JSON object only. No prose, no markdown fences. Inside JSON strings, escape "
        "double quotes as \\\" (the guide's defined terms like \\\"Covered Trip\\\" must be escaped) and newlines as \\n.\n\n"
        f"=== GUIDE TO BENEFITS: {GUIDE['title']} ===\n{GUIDE['text']}\n=== END OF GUIDE ===\n"
    )


def case_file(include_emails=True):
    c = STATE["claim"]
    lines = [
        "=== CASE FILE ===",
        f"Cardholder: {c['cardholder']}",
        f"Card: {c['card']}",
        f"Incident date: {c['incident_date']}",
        f"Amount claimed: ${c.get('amount_claimed', 'unknown')}",
        f"Cardholder's description: {c['incident']}",
        "",
        "Evidence documents (id - title):",
    ]
    for e in STATE["evidence"]:
        if e["available"]:
            lines.append(f"- {e['id']} - {e['title']}")
    lines.append("")
    for e in STATE["evidence"]:
        if e["available"]:
            lines.append(f"--- {e['id']}: {e['title']} ---\n{e['text']}")
    if include_emails and STATE["emails"]:
        lines.append("\n=== EMAIL HISTORY ===")
        for m in STATE["emails"]:
            att = ", ".join(m["attachments"]) or "none"
            lines.append(f"[{m['date']}] {m['from']} -> {m['to']} | {m['subject']} | attachments: {att}\n{m['body']}\n")
    return "\n".join(lines)


def parse_or_repair(label, messages, content):
    """Parse model JSON; if it is malformed, ask Ember once to return a corrected version."""
    try:
        return extract_json(content)
    except Exception as e:
        repair = messages + [
            {"role": "assistant", "content": content},
            {"role": "user", "content": f"That was not valid JSON ({e}). Return the SAME content as one valid JSON object. "
                                        "Escape every double quote inside string values as \\\" and every newline as \\n. Output JSON only."},
        ]
        m = ember_chat(label + " (json repair)", repair, max_tokens=4000, json_mode=True)
        return extract_json(m.get("content") or "")


def ask_json(label, task, max_tokens=2000):
    messages = [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": case_file() + "\n\n=== TASK ===\n" + task +
         "\n\nOutput valid JSON: escape double quotes inside strings as \\\" and newlines as \\n."},
    ]
    msg = ember_chat(label, messages, max_tokens=max_tokens, json_mode=True)
    return parse_or_repair(label, messages, msg.get("content") or "")


# --------------------------------------------------------------------------- agent tools (run locally, free)
def guide_chunks():
    chunks, page = [], None
    for block in re.split(r"(?m)^(?==== Page )", GUIDE["text"]):
        m = re.match(r"=== Page (\d+) ===", block)
        if m:
            page = int(m.group(1))
        for para in [p.strip() for p in block.split("\n") if p.strip()]:
            if para.startswith("==="):
                continue
            chunks.append({"page": page, "text": para})
    return chunks


def tool_search_guide(query):
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 1]
    scored = []
    for ch in guide_chunks():
        t = ch["text"].lower()
        score = sum(t.count(w) for w in words)
        if score:
            scored.append((score, ch))
    scored.sort(key=lambda x: -x[0])
    top = [c for _, c in scored[:3]]
    if not top:
        return "No matching passages."
    return "\n\n".join(f"(page {c['page']}) {c['text']}" for c in top)


def tool_get_document(evidence_id):
    e = evidence(evidence_id)
    if not e or not e["available"]:
        return f"No document with id {evidence_id} is available."
    return f"{e['id']} - {e['title']}\n{e['text']}"


def tool_list_sent_emails():
    rows = [f"[{m['date']}] to {m['to']}: {m['subject']} | attachments: {', '.join(m['attachments']) or 'none'}"
            for m in STATE["emails"] if m["direction"] == "out"]
    return "\n".join(rows) or "No emails sent yet."


TOOLS = [
    {"type": "function", "function": {
        "name": "search_guide", "description": "Keyword search over the Guide to Benefits. Returns matching clauses with page numbers.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "get_document", "description": "Read one evidence document by id (e.g. E1).",
        "parameters": {"type": "object", "properties": {"evidence_id": {"type": "string"}}, "required": ["evidence_id"]}}},
    {"type": "function", "function": {
        "name": "list_sent_emails", "description": "List every email the cardholder has sent, with dates and attachments.",
        "parameters": {"type": "object", "properties": {}}}},
]
TOOL_FUNCS = {
    "search_guide": lambda a: tool_search_guide(a.get("query", "")),
    "get_document": lambda a: tool_get_document(a.get("evidence_id", "")),
    "list_sent_emails": lambda a: tool_list_sent_emails(),
}

INVESTIGATE_TASK = """The benefits administrator just DENIED the claim (latest email in the history).
Investigate like a sharp consumer advocate:
1. Break the denial into its reasons and any clause it cites.
2. Use the tools to check what the guide ACTUALLY says (thresholds, definitions, "or" conditions, filing rules, appeal rights) and what the evidence and sent emails prove.
3. For each reason decide if the adjuster is right or wrong. Look for: wrong thresholds, misread definitions, clauses from the wrong benefit, documents that were in fact already sent, missing provision citations.
4. Verdict: "strong" (push back), "needs_more" (push back but evidence is thin) or "not_covered" (adjuster is right - be honest).
5. If pushing back, draft a reply email quoting the guide word for word.

Return JSON:
{"denial_reasons":[{"reason":"","cited_clause":""}],
 "findings":[{"adjuster_says":"","guide_says":"","quote":"exact guide text","section":"","page":0,"evidence":["E1"],"assessment":""}],
 "verdict":"strong|needs_more|not_covered","confidence":0,
 "summary":"one sentence for the cardholder",
 "rebuttal_email":{"subject":"","body":""},
 "attachments":["evidence ids to attach"]}"""


def investigate_live(round_no):
    msgs = [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": case_file() + "\n\n=== TASK ===\n" + INVESTIGATE_TASK},
    ]
    trace = []
    try:
        for _ in range(4):
            m = ember_chat(f"investigate #{round_no}", msgs, tools=TOOLS, max_tokens=2500)
            calls = m.get("tool_calls") or []
            if not calls:
                return parse_or_repair(f"investigate #{round_no}", msgs, m.get("content") or ""), trace
            msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
            for tc in calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                out = TOOL_FUNCS.get(name, lambda a: "Unknown tool")(args)
                trace.append({"tool": name, "args": args, "result_preview": out[:220]})
                with LOCK:
                    STATE["live_trace"] = list(trace)
                msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": out})
        msgs.append({"role": "user", "content": "Stop using tools. Return the final JSON now."})
        m = ember_chat(f"investigate #{round_no} (final)", msgs, max_tokens=2500, json_mode=True)
        return parse_or_repair(f"investigate #{round_no}", msgs, m.get("content") or ""), trace
    except EmberError as e:
        if "tool" not in str(e).lower():
            raise
        # Fallback if tool calling is unavailable: the whole guide is already in context.
        trace.append({"tool": "(fallback)", "args": {}, "result_preview": "Tool calling unavailable; reasoning over full guide in context."})
        return ask_json(f"investigate #{round_no}", INVESTIGATE_TASK, 2500), trace


# --------------------------------------------------------------------------- AI step dispatch (live or mock)
def is_mock():
    return STATE["mode"] == "mock"


def mock_result(key, index=None):
    item = MOCKS[key] if index is None else MOCKS[key][index]
    for u in item.get("usage_steps", [item.get("usage")]):
        if u:
            record_usage(f"{key} (simulated)", u, simulated=True)
    return copy.deepcopy(item["result"]), copy.deepcopy(item.get("trace", []))


def ai_eligibility():
    if is_mock():
        return mock_result("eligibility")[0]
    return ask_json("coverage check", """Decide whether the cardholder's situation is covered by a benefit in the guide.
Check every condition of the most relevant benefit against the evidence. Compute the estimated payout (sum of eligible expenses, capped by the limit) and the filing deadlines as real dates from the incident date.
List the documents the guide requires and whether we already have each one. Set missing_from_carrier=true if a document must come from the airline/carrier and we don't have it.
Return JSON:
{"covered":true,"benefit":"","summary":"one plain-English sentence",
 "conditions":[{"condition":"","met":true,"quote":"exact guide text","section":"","page":0,"evidence":["E1"]}],
 "estimated_payout":0,"limit":"",
 "deadlines":[{"what":"","date":"YYYY-MM-DD","quote":"exact guide text","section":"","page":0}],
 "documents":[{"name":"","have":true,"evidence_id":"E1 or null"}],
 "missing_from_carrier":false}""", 1800)


def ai_carrier_request():
    if is_mock():
        return mock_result("carrier_request")[0]
    return ask_json("airline request email", """Write a short email from the cardholder to the airline asking for a written statement confirming the cause and length of the delay, needed for an insurance claim. Include flight, date and booking reference if known.
Return JSON: {"subject":"","body":""}""", 600)


def ai_claim_draft():
    if is_mock():
        return mock_result("claim_draft")[0]
    return ask_json("claim email draft", """Write the claim submission email to the benefits administrator. Name the benefit and section, explain what happened in 2-3 sentences, itemize the expenses with a total, and list the attached documents required by the guide.
Attach every available evidence document that supports the claim.
Return JSON: {"subject":"","body":"","attachments":["E1"]}""", 1200)


def ai_investigate(round_no):
    if is_mock():
        return mock_result("investigate", min(round_no - 1, len(MOCKS["investigate"]) - 1))
    return investigate_live(round_no)


def ai_adjuster(round_no):
    """Simulated adjuster for CUSTOM claims (the demo scenario uses scripted replies)."""
    if round_no == 1:
        style = ("You are a hurried claims adjuster at the benefits administrator. Write a DENIAL of this claim that "
                 "sounds plausible but MISAPPLIES the guide in one realistic way (wrong threshold, a clause from a different "
                 "benefit, a definition read too narrowly, or a document wrongly called missing). Do not cite a section number.")
    else:
        style = ("You are a careful claims supervisor at the benefits administrator. Re-read the guide and the cardholder's "
                 "latest reply. If the cardholder is correct, APPROVE and state the amount. If they are still wrong under the "
                 "guide, DENY and cite the exact section.")
    return ask_json(f"simulated adjuster #{round_no}", style + """
Write as the administrator (sign as 'Claims Review Team'). Return JSON:
{"decision":"approve|deny","amount":0,"subject":"","body":""}""", 900)


def ai_escalation():
    return ask_json("escalation draft", """The claim was denied twice after reconsideration. Draft a concise complaint email to the card issuer's
executive customer care, summarizing the claim, each denial, why each is wrong under the guide (quote it exactly), and asking for review.
Mention that the cardholder may file a complaint with the CFPB if unresolved. Return JSON: {"subject":"","body":""}""", 1200)


# --------------------------------------------------------------------------- state machine
def new_state(scenario, mode):
    return {
        "mode": mode, "kind": scenario["kind"], "phase": "new", "round": 0,
        "busy": False, "busy_label": "", "busy_detail": "", "busy_since": 0, "error": None, "closed": False, "outcome": None,
        "claim": copy.deepcopy(scenario["claim"]), "guide_title": scenario["guide_title"],
        "evidence": copy.deepcopy(scenario["evidence"]),
        "stages": [{"id": i, "title": t, "status": "todo", "note": ""} for i, t in STAGES],
        "events": [], "emails": [], "reasoning": [], "pending": None, "eligibility": None,
        "live_trace": [], "calls": [],
        "cost": {"calls": 0, "input": 0, "cached": 0, "output": 0, "usd": 0.0,
                 "simulated": mode == "mock", "budget": BUDGET_USD, "session_live_usd": SPEND["usd"]},
        "model": MODEL, "has_key": bool(API_KEY),
    }


def reset(scenario=None, mode=None):
    global SCENARIO
    scenario = scenario or json.loads((DATA / "demo_scenario.json").read_text())
    if scenario.get("guide_file"):
        GUIDE["text"] = (DATA / scenario["guide_file"]).read_text()
    else:
        GUIDE["text"] = scenario["guide_text"]
    GUIDE["title"] = scenario["guide_title"]
    if mode is None:
        mode = "mock" if (FORCE_MOCK or not API_KEY) else "live"
    if scenario["kind"] == "custom":
        mode = "live"
    SCENARIO = scenario
    with LOCK:
        STATE.clear()
        STATE.update(new_state(scenario, mode))
        if mode == "live" or os.environ.get("SNAP_ALL"):
            import shutil
            shutil.rmtree(RUN_DIR, ignore_errors=True)
            SNAP["n"] = 0
            snapshot("start")


def phase_intake():
    c = STATE["claim"]
    set_stage("intake", "done", c["cardholder"])
    n = sum(1 for e in STATE["evidence"] if e["available"])
    add_event("intake", "Claim received", f"{c['card']} - {n} documents uploaded")
    set_stage("eligibility", "active")
    STATE["phase"] = "intake_done"


def phase_eligibility():
    r = ai_eligibility()
    for cond in r.get("conditions", []):
        cond["verified"] = verify_quote(cond.get("quote", ""))
    for d in r.get("deadlines", []):
        d["verified"] = verify_quote(d.get("quote", ""))
    with LOCK:
        STATE["eligibility"] = r
        add_reasoning({"type": "eligibility", "title": "Coverage check", "data": r})
        if not r.get("covered"):
            set_stage("eligibility", "failed", "Not covered")
            add_event("eligibility", "Not covered", r.get("summary", ""), "bad")
            STATE["closed"], STATE["outcome"] = True, "not_covered"
            set_stage("resolved", "failed", "Not covered - honest answer")
            return
        set_stage("eligibility", "done", f"Covered - est. ${r.get('estimated_payout', 0):,.2f}")
        add_event("eligibility", "Covered", r.get("summary", ""), "good")
        set_stage("carrier", "active")
        STATE["phase"] = "eligible"


def phase_carrier_request():
    r = ai_carrier_request()
    c = STATE["claim"]
    with LOCK:
        add_email("out", c["agent_email"], c["carrier"], r["subject"], r["body"], [], "carrier_request",
                  {"auto": True, "why": "Routine request - sent automatically"})
        add_event("carrier", "Asked the airline for a delay statement", "Required by the guide; sent automatically", "info")
        set_stage("carrier", "waiting", "Waiting for airline")
        STATE["phase"] = "carrier_requested"


def phase_carrier_reply():
    c = STATE["claim"]
    if STATE["kind"] == "demo":
        rep = SCENARIO["scripted"]["carrier_reply"]
        subject, body, atts = rep["subject"], rep["body"], rep["attachments"]
    else:
        r = ask_json("simulated airline reply", """Act as the airline's customer relations team. Based ONLY on the cardholder's description, write
a short reply email and a 'statement of flight irregularity' confirming the facts they described (cause and length of delay).
Return JSON: {"subject":"","body":"","statement":""}""", 800)
        subject, body, atts = r["subject"], r["body"], ["E6"]
        STATE["evidence"].append({"id": "E6", "title": "Airline statement of delay cause (simulated)",
                                  "available": False, "text": r.get("statement", "")})
    with LOCK:
        for a in atts:
            e = evidence(a)
            if e:
                e["available"] = True
        add_email("in", c["carrier"], c["agent_email"], subject, body, atts, "carrier_reply")
        add_event("carrier", "Airline statement received", "Added to evidence as E6", "good")
        set_stage("carrier", "done", "Statement received")
        set_stage("filed", "active")
        STATE["phase"] = "letter_received"


def make_pending(kind, subject, body, attachments, why):
    c = STATE["claim"]
    unverified = [q for q in quotes_in_text(body) if not verify_quote(q)]
    STATE["pending"] = {
        "kind": kind, "to": c["administrator"], "subject": subject, "body": body,
        "attachments": [a for a in attachments if evidence(a) and evidence(a)["available"]],
        "why": why, "warnings": [f'Quote not found word-for-word in the guide: "{q[:80]}..."' for q in unverified],
        "verified_quotes": len(quotes_in_text(body)) - len(unverified),
    }


def phase_draft_claim():
    r = ai_claim_draft()
    with LOCK:
        make_pending("claim", r["subject"], r["body"], r.get("attachments", []),
                     "Filing the claim makes statements on your behalf, so it needs your OK.")
        set_stage("filed", "waiting", "Waiting for your approval")
        add_event("filed", "Claim drafted", "Review and approve to send", "action")


def phase_review():
    c = STATE["claim"]
    rnd = STATE["round"]
    if STATE["kind"] == "demo":
        script = SCENARIO["scripted"]["adjuster"]
        r = copy.deepcopy(script[min(rnd - 1, len(script) - 1)])
    else:
        r = ai_adjuster(rnd)
    with LOCK:
        add_email("in", c["administrator"], c["agent_email"], r["subject"], r["body"], [], f"review{min(rnd, 3)}",
                  {"decision": r["decision"]})
        if r["decision"] == "approve":
            amt = float(r.get("amount") or c.get("amount_claimed") or 0)
            STATE["approved_amount"] = amt
            set_stage("review", "done", f"Approved ${amt:,.2f}")
            set_stage("investigate", "done" if rnd > 1 else "skipped")
            set_stage("rebuttal", "done" if rnd > 1 else "skipped")
            add_event("review", f"Approved: ${amt:,.2f}", f"After {rnd - 1} push-back round(s)", "good")
            set_stage("resolved", "active")
            STATE["phase"] = "approved"
        else:
            set_stage("review", "failed", f"Denied (round {rnd})")
            add_event("review", f"Denied - round {rnd}", r["body"].split("\n\n")[1][:160] if "\n\n" in r["body"] else "", "bad")
            set_stage("investigate", "active")
            set_stage("rebuttal", "todo")
            STATE["phase"] = "denied"


def phase_investigate():
    rnd = STATE["round"]
    STATE["live_trace"] = []
    if rnd > 2:
        phase_escalate()
        return
    r, trace = ai_investigate(rnd)
    for f in r.get("findings", []):
        f["verified"] = verify_quote(f.get("quote", ""))
    try:
        c = float(r.get("confidence") or 0)
        r["confidence"] = round(c * 100) if 0 < c <= 1 else round(c)
    except (TypeError, ValueError):
        pass
    with LOCK:
        add_reasoning({"type": "investigation", "title": f"Investigation - denial #{rnd}", "data": r, "trace": trace})
        verdict = r.get("verdict", "needs_more")
        set_stage("investigate", "done", f"{verdict.replace('_', ' ')} ({r.get('confidence', '?')}%)")
        add_event("investigate", f"Verdict: {verdict.replace('_', ' ')}", r.get("summary", ""),
                  "good" if verdict == "strong" else ("bad" if verdict == "not_covered" else "info"))
        if verdict == "not_covered":
            STATE["closed"], STATE["outcome"] = True, "accepted_denial"
            set_stage("rebuttal", "skipped")
            set_stage("resolved", "failed", "Denial is correct - agent stopped")
            add_event("resolved", "Agent agrees with the denial", "Not pushing a weak claim", "bad")
            return
        em = r.get("rebuttal_email") or {}
        make_pending("rebuttal", em.get("subject", "Re: claim"), em.get("body", ""), r.get("attachments", []),
                     "Push-back email quoting your guide. Every quote is checked against the guide text.")
        set_stage("rebuttal", "waiting", "Waiting for your approval")
        STATE["phase"] = "awaiting_rebuttal"


def phase_escalate():
    r = ai_escalation() if not is_mock() else {
        "subject": "Complaint: claim denied twice", "body": "(escalation draft is only generated in live mode)"}
    with LOCK:
        make_pending("escalation", r["subject"], r["body"], [], "Escalation to the card issuer after two denials.")
        STATE["pending"]["to"] = "Card issuer - Executive Customer Care"
        set_stage("rebuttal", "waiting", "Escalation ready")
        add_event("rebuttal", "Escalation drafted", "Two reconsiderations failed", "action")


def phase_paid():
    amt = STATE.get("approved_amount", 0)
    with LOCK:
        set_stage("resolved", "done", f"${amt:,.2f} paid")
        add_event("resolved", f"Paid ${amt:,.2f} to {STATE['claim']['card']}", f"{sim_date('paid')}", "good")
        STATE["closed"], STATE["outcome"] = True, "paid"


def approve(subject, body):
    p = STATE["pending"]
    if not p:
        return
    c = STATE["claim"]
    p["subject"], p["body"] = subject or p["subject"], body or p["body"]
    if p["kind"] == "claim":
        date_key = "filed"
    elif p["kind"] == "rebuttal":
        date_key = f"rebuttal{min(STATE['round'], 2)}"
    else:
        date_key = "escalation"
    add_email("out", c["agent_email"], p["to"], p["subject"], p["body"], p["attachments"], date_key,
              {"approved_by_user": True})
    STATE["pending"] = None
    if p["kind"] == "claim":
        set_stage("filed", "done", f"Sent {sim_date('filed')}")
        add_event("filed", "Claim filed", f"{len(p['attachments'])} documents attached", "good")
        STATE["round"] = 1
        set_stage("review", "active")
        STATE["phase"] = "filed"
    elif p["kind"] == "rebuttal":
        set_stage("rebuttal", "done", f"Round {STATE['round']} sent")
        add_event("rebuttal", f"Push-back #{STATE['round']} sent", "Quoted the guide + attached evidence", "good")
        STATE["round"] += 1
        set_stage("review", "active")
        STATE["phase"] = "filed"
    else:
        set_stage("rebuttal", "done", "Escalated")
        set_stage("resolved", "waiting", "Escalated to issuer")
        add_event("resolved", "Escalated to card issuer", "Next: CFPB complaint if unresolved", "action")
        STATE["closed"], STATE["outcome"] = True, "escalated"


PHASES = {
    "new": ("Reading your claim", phase_intake),
    "intake_done": ("Ember is reading your Guide to Benefits", phase_eligibility),
    "eligible": ("Drafting a request to the airline", phase_carrier_request),
    "carrier_requested": ("Waiting for the airline (fast-forwarding)", phase_carrier_reply),
    "letter_received": ("Ember is drafting your claim", phase_draft_claim),
    "filed": ("Adjuster is reviewing (fast-forwarding)", phase_review),
    "denied": ("Ember is investigating the denial", phase_investigate),
    "approved": ("Waiting for payment", phase_paid),
}


RUN_DIR = ROOT / "runs" / "latest"
SNAP = {"n": 0}


def snapshot(tag):
    """Save each screen state of a LIVE run (used to build the demo video)."""
    if STATE.get("mode") != "live" and not os.environ.get("SNAP_ALL"):
        return
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        SNAP["n"] += 1
        (RUN_DIR / f"{SNAP['n']:03d}_{tag}.json").write_text(json.dumps(STATE))
    except Exception:
        pass


def step():
    with LOCK:
        if STATE["busy"] or STATE["pending"] or STATE["closed"]:
            return
        ph = STATE["phase"]
        if ph not in PHASES:
            return
        label, fn = PHASES[ph]
        STATE["busy"], STATE["busy_label"], STATE["error"] = True, label, None
        STATE["busy_since"], STATE["busy_detail"] = __import__("time").time(), ""
        snapshot("busy")
    try:
        fn()
    except Exception as e:
        traceback.print_exc()
        with LOCK:
            STATE["error"] = str(e)
    finally:
        with LOCK:
            STATE["busy"], STATE["busy_label"] = False, ""
            snapshot("done")


# --------------------------------------------------------------------------- custom claims
def build_custom(payload):
    guide_text = payload.get("guide_text", "").strip()
    if payload.get("guide_pdf_b64"):
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError("PDF upload needs `pip install pypdf` (or paste the guide text instead).")
        reader = PdfReader(io.BytesIO(base64.b64decode(payload["guide_pdf_b64"])))
        guide_text = "\n".join(f"=== Page {i + 1} ===\n{p.extract_text() or ''}" for i, p in enumerate(reader.pages))
    if len(guide_text) < 200:
        raise ValueError("Please provide the Guide to Benefits (paste text or upload a PDF).")
    ev = []
    for i, block in enumerate([b.strip() for b in re.split(r"(?m)^---\s*$", payload.get("evidence", "")) if b.strip()]):
        title, _, text = block.partition("\n")
        ev.append({"id": f"E{i + 1}", "title": title.strip()[:80], "available": True, "text": text.strip() or title})
    return {
        "kind": "custom",
        "guide_title": payload.get("guide_title") or "Uploaded Guide to Benefits",
        "guide_text": guide_text,
        "claim": {
            "id": "CUSTOM-1",
            "cardholder": payload.get("cardholder") or "Cardholder",
            "card": payload.get("card") or "My credit card",
            "incident_date": payload.get("incident_date") or dt.date.today().isoformat(),
            "incident": payload.get("incident") or "",
            "amount_claimed": payload.get("amount") or "unknown",
            "agent_email": "me.claims@claimpilot.example",
            "administrator": "Benefits Administrator <claims@administrator.example>",
            "carrier": "Airline / Merchant Customer Relations <care@carrier.example>",
        },
        "evidence": ev,
    }


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            with LOCK:
                return self._send(200, json.dumps(STATE))
        if path == "/api/guide":
            return self._json({"title": GUIDE["title"], "text": GUIDE["text"]})
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            body = self._body()
            if path == "/api/next":
                step()
            elif path == "/api/intake":
                with LOCK:
                    if STATE["phase"] == "new":
                        for k in ("cardholder", "card", "incident"):
                            if body.get(k):
                                STATE["claim"][k] = body[k].strip()
                        if body.get("amount"):
                            try:
                                STATE["claim"]["amount_claimed"] = float(str(body["amount"]).replace("$", "").replace(",", ""))
                            except ValueError:
                                pass
                step()
            elif path == "/api/approve":
                with LOCK:
                    approve(body.get("subject"), body.get("body"))
                    snapshot("approved")
            elif path == "/api/reset":
                mode = body.get("mode")
                if mode == "live" and not API_KEY:
                    return self._json({"error": "No MODEL_API_KEY set - add it to .env to use live mode."}, 400)
                reset(mode=mode)
            elif path == "/api/custom":
                if not API_KEY:
                    return self._json({"error": "Custom claims need live Muse Ember. Add MODEL_API_KEY to .env."}, 400)
                reset(build_custom(body), mode="live")
            else:
                return self._send(404, "not found", "text/plain")
            with LOCK:
                return self._send(200, json.dumps(STATE))
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": str(e)}, 400)


def main():
    reset()
    print(f"ClaimPilot running on http://localhost:{PORT}")
    print(f"Mode: {STATE['mode'].upper()}  |  model: {MODEL}  |  key: {'set' if API_KEY else 'NOT set (offline mock)'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
