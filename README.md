# ClaimPilot

**Your credit card already insures you. ClaimPilot reads the fine print, files the claim, and pushes back until you're paid.**

Over 80% of cardholders don't know all the benefits their card includes, such as trip delay, cell phone protection and extended warranty. Even people who do know often give up when a claim gets denied. ClaimPilot is an agent built on **Meta Muse Ember** that handles the whole process:

1. **Coverage check:** reads your card's Guide to Benefits and tells you whether you're covered, how much, and by when, quoting the exact clauses.
2. **Gathers evidence:** spots missing documents (e.g. the airline's statement of delay cause) and requests them.
3. **Files the claim:** drafts the submission with every required document attached.
4. **Pushes back:** when the adjuster denies the claim, it investigates with tools (searches the guide, reads the evidence, checks what was already sent), decides honestly whether the denial is wrong, and drafts a rebuttal that quotes the guide word for word.
5. **Repeats until resolved:** another round if needed, then escalation to the issuer (CFPB mentioned as the next step).

You stay in control: **nothing that speaks for you is sent without your approval**, and every quote is **verified against the guide text** before you see it.

---

## Run it (about 1 minute)

Needs Python 3.9+ and nothing else.

```bash
cd claimpilot
python app.py
# open http://localhost:8000
```

- **No API key** → runs in **offline mock mode** (canned Ember outputs, simulated token counts). Useful for UI work and as a safety net.
- **Live Muse Ember:** copy `.env.example` to `.env` and set your key:

```
MODEL_API_KEY=your_meta_model_api_key
```

Restart, and the badge shows **LIVE · muse-ember-1.0**. Use the header button to switch between live and mock at any time.

Optional: `pip install pypdf` lets you upload a PDF guide in "New claim from my own guide".

---

## How Muse Ember is used

| Step | Ember call | Why Ember fits |
|---|---|---|
| Coverage check | Reads the full guide plus evidence and returns structured JSON (conditions, quotes, payout, deadlines, documents) | Long-document analysis and extraction |
| Airline request / claim draft | Short structured drafts | Cheap output |
| **Denial investigation** | **Agent loop with tool calling**: `search_guide`, `get_document`, `list_sent_emails`, then a verdict and rebuttal | Tool calls and routing, Ember's core strength |
| Custom claims | Ember also plays the airline and a realistic adjuster, so you can test any guide | |

**Cost design:** the guide sits at the start of every prompt as a stable prefix, so after the first read it is served from Ember's prompt cache ($0.004/M instead of $0.10/M). Tools run locally and cost nothing. Reasoning effort defaults to `low`.

**A full claim (coverage check, two denials, two rebuttals, approval) costs well under one cent.** The live cost meter in the header shows real per-call tokens and dollars; click it for a breakdown and for how many claims $10 would cover.

## Safety and honesty

- **Quote verification:** every quoted clause is checked word for word against the guide text. Mismatches get a ⚠ warning before sending.
- **Human approval:** filing, rebuttals and escalations all need one tap from you. Only routine requests (asking the airline for a delay statement) go out automatically.
- **Honest verdicts:** if the denial is actually correct, the agent says so and stops, instead of arguing a weak claim.
- **Demo data is fictional:** Kestrel Bank, ClaimRight Benefit Services and Bluecrest Airlines are made-up companies. The adjuster and airline replies are scripted (demo) or simulated by Ember (custom claims). Nothing is sent to real companies.

## Demo scenario

Alex's flight was delayed 7h 25m by a mechanical failure, with an overnight hotel stay, for **$306.23** in expenses.

- **Denial #1:** "Trip delay requires 12 hours." → The agent finds that §3.1 says *6 hours **or** an overnight stay*, notices the 12-hour figure comes from §6.1 Baggage Delay, and points out that the denial cited no provision (§5.1 requires one).
- **Denial #2:** "We never received your statement." → The agent checks the sent emails, finds the statement was attached on Nov 17, and cites §4.3 (emailed documents count as received on the date sent).
- **Approved: $306.23.**

## Project layout

```
app.py                       server + agent state machine + Ember client + tools (stdlib only)
static/index.html            single-page UI: timeline, inbox, reasoning, approvals, cost meter
data/kestrel_voyager_guide.txt   fictional Guide to Benefits
data/demo_scenario.json      claim, evidence, scripted airline/adjuster replies
data/mock_responses.json     offline fallback outputs
```

## What's next

Real inbox integration (Gmail), live flight-status and delay-cause data, more benefits (cell phone, purchase protection, extended warranty, rental car), automatic deadline reminders, and filing directly on benefit-administrator portals.
