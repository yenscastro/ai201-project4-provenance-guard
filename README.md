# Provenance Guard

A backend API that classifies submitted text as human-written or AI-generated, surfaces a transparency label to users, and handles creator appeals — a plug-in provenance layer for any creative sharing platform.

**Tech stack:** Flask · Groq API (llama-3.3-70b-versatile) · SQLite · Flask-Limiter

---

## Table of Contents

1. [What It Does](#what-it-does)
2. [Architecture](#architecture)
3. [Detection Signals](#detection-signals)
4. [Confidence Scoring](#confidence-scoring)
5. [Transparency Labels](#transparency-labels)
6. [Appeals Workflow](#appeals-workflow)
7. [Rate Limiting](#rate-limiting)
8. [Audit Log](#audit-log)
9. [Known Limitations](#known-limitations)
10. [API Reference](#api-reference)
11. [Setup](#setup)
12. [Spec Reflection](#spec-reflection)
13. [AI Usage](#ai-usage)

---

## What It Does

Creative platforms face a growing challenge: when AI-generated content is indistinguishable from human work at a glance, trust erodes — for readers and for genuine human creators. Provenance Guard addresses this by providing:

- **Dual-signal detection** — an LLM semantic analysis and a structural heuristic engine run independently and combine into a single confidence score.
- **Calibrated uncertainty** — the system acknowledges when it cannot determine origin rather than forcing a binary verdict.
- **Transparency labels** — human-readable notices attached to content so readers can make informed judgments.
- **Creator appeals** — a formal path for misclassified creators to contest the result and trigger human review.
- **Full auditability** — every submission and appeal is written to a structured SQLite log.

---

## Architecture

A piece of text enters the system through `POST /submit`. The rate limiter checks if the caller has exceeded their quota. If allowed, the text flows through two independent detection signals:

1. **LLM semantic analysis** via Groq's Llama model — evaluates stylistic coherence, voice, and AI-typical patterns holistically.
2. **Stylometric heuristic engine** — computes sentence length variance, type-token ratio, and punctuation density using pure Python.

Both signals return scores between `0.0` (confidently human) and `1.0` (confidently AI). These feed into a weighted combiner that produces a final confidence score. The score maps to one of three transparency label variants, and the full result is written to the audit log before the response is returned.

```
  Creator
    │
    │  POST /submit {text, creator_id}
    ▼
┌──────────────┐
│ Rate Limiter │────── 429 if exceeded
└──────────────┘
    │ allowed
    ▼
┌─────────────────────────────────────────┐
│           Flask Application             │
│                                         │
│  ┌─────────────────────┐                │
│  │ Generate content_id │                │
│  └─────────────────────┘                │
│              │                          │
│              ▼                          │
│  ┌───────────────────────┐              │
│  │ Signal 1: Groq LLM    │              │
│  │ → llm_score (0.0-1.0) │              │
│  └───────────────────────┘              │
│              │                          │
│              ▼                          │
│  ┌───────────────────────┐              │
│  │ Signal 2: Stylometric │              │
│  │ → stylo_score (0.0-1.0)│             │
│  └───────────────────────┘              │
│              │                          │
│              ▼                          │
│  ┌──────────────────────────┐           │
│  │ Confidence Scorer        │           │
│  │ (weighted avg, 55/45)    │           │
│  │ → final_score (0.0-1.0)  │           │
│  └──────────────────────────┘           │
│              │                          │
│              ▼                          │
│  ┌──────────────────────────┐           │
│  │ Label Generator          │           │
│  │ ≤0.30 → likely_human     │           │
│  │ 0.31–0.69 → uncertain    │           │
│  │ ≥0.70 → likely_ai        │           │
│  └──────────────────────────┘           │
│              │                          │
│              ▼                          │
│  ┌──────────────────────────┐           │
│  │ Audit Logger (SQLite)    │           │
│  └──────────────────────────┘           │
└──────────────┼──────────────────────────┘
               │
               ▼
         JSON Response
```

---

## Detection Signals

### Signal 1 — LLM Semantic Analysis (Groq)

The system sends the submitted text to `llama-3.3-70b-versatile` via the Groq API with a system prompt that instructs it to return a JSON object containing a `score` (0.0–1.0) and `reasoning`. The model evaluates:

- Narrative voice and emotional authenticity
- Natural variation in sentence rhythm
- Personal idiosyncrasies and informal patterns
- Semantic coherence patterns typical of language models (generic transitions, hedging phrases, uniform paragraph cadence)

**Weight in final score:** 55%

**Blind spots:** Highly formal human writing, non-native speakers with academic styles, AI explicitly prompted to mimic human quirks, very short texts with limited context.

**Fallback:** If the API call fails for any reason, the signal returns `0.5` with an error description — the endpoint never crashes due to a Groq failure.

### Signal 2 — Stylometric Heuristic Analysis (Pure Python)

Three structural properties are computed directly from the text, each normalized to 0–1 where 1 = AI-like:

| Metric | How computed | Human pole | AI pole |
|--------|-------------|------------|---------|
| Sentence-length CV | std_dev(sentence word counts) / mean | CV ≥ 0.7 → 0.0 | CV ≤ 0.3 → 1.0 |
| Type-token ratio | unique content words / total content words | TTR ≥ 0.75 → 0.0 | TTR ≤ 0.45 → 1.0 |
| Punctuation density | punctuation chars / total chars | density ≥ 0.04 → 0.0 | density ≤ 0.015 → 1.0 |

Common function words (`a`, `an`, `the`, `is`, `it`, `of`, `to`, `in`, `and`) are excluded from the TTR calculation so the metric captures meaningful vocabulary diversity rather than grammatical noise.

The three normalized values are averaged into a single stylometric score.

**Weight in final score:** 45%

**Blind spots:** Poetry and stylized prose with intentional repetition, heavily edited professional writing with uniform sentence lengths, stream-of-consciousness text with minimal punctuation, very short texts where statistics are unreliable (<50 words).

**Why two independent signals?** One is semantic (what the writing means and how it flows), the other is structural (measurable surface properties). They can agree, disagree, or both be uncertain — and the combination is more informative than either alone.

---

## Confidence Scoring

### Weighted Combination

```
final_score = (llm_score × 0.55) + (stylometric_score × 0.45)
```

The LLM receives slightly more weight because it captures semantic context that structural heuristics cannot.

### Attribution Thresholds

| Score range | Attribution | Label variant |
|-------------|-------------|---------------|
| ≤ 0.30 | `likely_human` | High-Confidence Human |
| 0.31–0.69 | `uncertain` | Uncertain Origin |
| ≥ 0.70 | `likely_ai` | High-Confidence AI |

**Why asymmetric thresholds?** The uncertain zone (0.31–0.69) is deliberately wider than either confident zone. Labeling human work as AI-generated causes real harm — credibility damage and potential removal from platforms. By requiring stronger signal consensus before committing to `likely_ai`, the system errs toward protecting human creators.

### Example Submissions

**Example 1 — Clearly AI-generated**

> "Artificial intelligence represents a transformative paradigm shift in modern society. It is important to note that while the benefits of AI are numerous, it is equally essential to consider the ethical implications. Furthermore, stakeholders across various sectors must collaborate to ensure responsible deployment."

| Signal | Score |
|--------|-------|
| LLM score | 0.80 |
| Stylometric score | 0.5890 |
| **Final confidence** | **0.7051** |
| Attribution | `likely_ai` |

**Example 2 — Clearly human-written**

> "ok so i finally tried that new ramen place downtown and honestly? underwhelming. the broth was fine but they put WAY too much sodium in it and i was thirsty for like three hours after. my friend got the spicy version and said it was better. probably will not go back unless someone drags me there"

| Signal | Score |
|--------|-------|
| LLM score | 0.20 |
| Stylometric score | 0.42 |
| **Final confidence** | **0.299** |
| Attribution | `likely_human` |

Both signals agree in the clear cases, producing scores near the extremes. The two-signal design shows its value in the borderline cases where they diverge — the weighted average lands in the uncertain zone rather than forcing a wrong confident verdict.

---

## Transparency Labels

Every classified submission receives one of three user-facing label variants depending on its confidence score. These are returned in the `label` field of the `POST /submit` response and stored in the audit log.

### High-Confidence AI (score ≥ 0.70)

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📋 Content Attribution Notice

Our analysis suggests this content was likely 
AI-generated.

Confidence: High

We detected patterns in sentence structure, word 
choice, and stylistic consistency that are commonly 
associated with AI-assisted writing. This label is 
provided for transparency — it does not remove or 
alter the content.

Was this classification incorrect? You can appeal.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### Uncertain Origin (score 0.31–0.69)

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📋 Content Attribution Notice

We could not determine with confidence whether 
this content was human-written or AI-generated.

Confidence: Low

Our analysis produced mixed or inconclusive signals. 
The creator's claimed attribution stands. We 
recommend readers use their own judgment.

Was this classification incorrect? You can appeal.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### High-Confidence Human (score ≤ 0.30)

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📋 Content Attribution Notice

Our analysis suggests this content was likely 
human-written.

Confidence: High

We detected natural variation in sentence rhythm, 
personal voice, and vocabulary diversity that are 
commonly associated with human writing. This work 
is attributed to its creator.

Was this classification incorrect? You can appeal.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

The uncertain label explicitly states "The creator's claimed attribution stands" — this was a deliberate design decision. A label that is merely ambiguous without affirming the creator's position would undermine trust rather than build it.

---

## Appeals Workflow

If a creator believes their content was misclassified, they submit `POST /appeal` with their `content_id` and a plain-text explanation.

```
  Creator
    │
    │  POST /appeal {content_id, creator_reasoning}
    ▼
┌─────────────────────────────────────────┐
│           Flask Application             │
│                                         │
│  ┌─────────────────────┐                │
│  │ Find submission by  │                │
│  │ content_id          │──── 404 if not │
│  └─────────────────────┘     found      │
│              │ found                    │
│              ▼                          │
│  ┌─────────────────────┐                │
│  │ Update status to    │                │
│  │ "under_review"      │                │
│  └─────────────────────┘                │
│              │                          │
│              ▼                          │
│  ┌──────────────────────────┐           │
│  │ Audit Logger (SQLite)    │           │
│  │ Append appeal entry      │           │
│  └──────────────────────────┘           │
└──────────────┼──────────────────────────┘
               │
               ▼
         {"status": "under_review", "message": "..."}
```

The system:
1. Verifies the `content_id` exists in the audit log.
2. Updates the original submission's status from `classified` to `under_review`.
3. Inserts a new `event_type = "appeal"` row preserving the original classification data alongside the appeal reasoning and timestamp.
4. Returns confirmation — `GET /log` will show both the original submission and the appeal event.

Duplicate appeals on the same `content_id` are accepted; the system does not penalize repeated submissions.

---

## Rate Limiting

**Limits:** 10 submissions per minute · 100 submissions per day · per IP address

Limiting applies only to `POST /submit`. The appeal and log endpoints are unrestricted.

**Reasoning behind the numbers:**

- **10/minute** — A human writer submitting individual pieces in quick succession comfortably stays under this. A script flooding the endpoint hits it on the 11th request.
- **100/day** — Covers a prolific creator submitting throughout the day (~4 pieces per hour) while preventing automated bulk scanning of an entire platform's content library.

**Rate limiting in action** — 12 rapid requests to `POST /submit`, showing the 11th triggers a 429:

```
200
200
200
200
200
200
200
200
200
200
429
429
```

---

## Audit Log

Every submission and appeal is persisted in a local SQLite database (`provenance_guard.db`). The schema captures:

| Field | Description |
|-------|-------------|
| `content_id` | UUID linking submission and any subsequent appeal |
| `creator_id` | Identifier supplied by the caller |
| `timestamp` | UTC ISO-8601 |
| `event_type` | `submission` or `appeal` |
| `llm_score` | Raw Groq signal output |
| `stylometric_score` | Raw heuristic signal output |
| `confidence` | Final weighted score |
| `attribution` | `likely_human`, `uncertain`, or `likely_ai` |
| `label_text` | Full text of the transparency label shown to the user |
| `status` | `classified` or `under_review` |
| `appeal_reasoning` | Creator's explanation (appeal rows only) |
| `appeal_timestamp` | UTC ISO-8601 (appeal rows only) |

Example entries from `GET /log` showing a submission and its subsequent appeal on the same `content_id`:

```json
[
    {
        "content_id": "fdd731c2-46a7-4d32-a52d-26086669f9e7",
        "creator_id": "test-user-1",
        "timestamp": "2026-06-30T06:54:08.819116+00:00",
        "event_type": "submission",
        "attribution": "uncertain",
        "confidence": 0.3077,
        "llm_score": 0.2,
        "stylometric_score": 0.4393,
        "status": "under_review"
    },
    {
        "content_id": "fdd731c2-46a7-4d32-a52d-26086669f9e7",
        "creator_id": "test-user-1",
        "timestamp": "2026-06-30T06:55:42.746620+00:00",
        "event_type": "appeal",
        "attribution": "uncertain",
        "confidence": 0.3077,
        "appeal_reasoning": "I wrote this myself from personal experience.",
        "status": "under_review"
    }
]
```

The `GET /log` endpoint supports a `?limit=N` query parameter (default 20, max 200) and returns entries newest-first.

---

## Known Limitations

**1. Non-native English speakers with formal writing styles**
Writers who learned English formally may produce text with uniform sentence structures and limited idiomatic expressions. Both signals can misclassify this as AI-generated. The appeal workflow is the primary mitigation — the system is designed to make contesting a classification low-friction.

**2. Poetry and stylized prose**
Intentional repetition, constrained vocabulary, and unusual punctuation patterns — hallmarks of creative writing — register as AI-like in the stylometric signal and can confuse the semantic signal too. This is a known blind spot of structural heuristics applied to non-prose forms.

**3. Very short texts (< 50 words)**
Statistical heuristics become unreliable on small samples. Sentence-length CV and type-token ratio are meaningful only with enough data points. Both signals will tend toward uncertain on short submissions.

**4. Adversarial prompting**
AI models prompted to mimic specific human styles — include typos, vary sentence length dramatically, inject personal-sounding anecdotes — can partially evade both signals. Perfect detection is an unsolved problem. This system prioritizes honest uncertainty over false confidence: landing in the uncertain zone is a valid and correct outcome.

---

## API Reference

### `POST /submit`

Classify a piece of text. Rate limited to 10 requests/minute and 100 requests/day per IP.

**Request**
```json
{
  "text": "string (required, max 10,000 characters)",
  "creator_id": "string (required)"
}
```

**Response 200**
```json
{
  "content_id": "4d1d4040-502e-451e-ad9b-b4f2a67d6489",
  "attribution": "likely_ai",
  "confidence": 0.7051,
  "label": "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n📋 Content Attribution Notice\n...",
  "signals": {
    "llm_score": 0.8,
    "stylometric_score": 0.589
  }
}
```

**Response 400** — missing or invalid fields  
**Response 429** — rate limit exceeded

---

### `POST /appeal`

File an appeal against a classification.

**Request**
```json
{
  "content_id": "uuid-string (required)",
  "creator_reasoning": "string (required)"
}
```

**Response 200**
```json
{
  "content_id": "4d1d4040-502e-451e-ad9b-b4f2a67d6489",
  "status": "under_review",
  "message": "Appeal received. A human reviewer will evaluate this classification."
}
```

**Response 404**
```json
{
  "error": "Content ID not found."
}
```

---

### `GET /log`

Retrieve recent audit log entries.

**Query parameters**

| Parameter | Default | Max | Description |
|-----------|---------|-----|-------------|
| `limit` | 20 | 200 | Number of entries to return |

**Response 200** — array of audit log objects, newest first.

---

### `GET /`

Health check. Returns `{"status": "ok", "service": "Provenance Guard"}`.

---

## Setup

### Prerequisites

- Python 3.10+
- A free [Groq API key](https://console.groq.com) (no credit card required)

### Installation

```bash
git clone <repo-url>
cd ai201-project4-provenance-guard

python -m venv .venv
# Windows
.\.venv\Scripts\activate
# macOS/Linux
source .venv/bin/activate

pip install -r requirements.txt
```

### Configuration

Create a `.env` file in the project root:

```
GROQ_API_KEY=your_key_here
```

The `.env` file is listed in `.gitignore` — never commit your real key.

### Running

```bash
python app.py
```

The server starts at `http://localhost:5000`. On startup it:
1. Initializes the SQLite database (creates `provenance_guard.db` if absent)
2. Runs a migration to add any columns introduced after the initial schema
3. Prints a self-test showing stylometric scores for four reference texts
4. Starts the Flask development server

---

## Spec Reflection

**One way the spec helped:** Writing out the three transparency label variants in the planning document before writing any code forced careful thinking about what a non-technical user would actually see. This revealed that the uncertain label needed to explicitly state "The creator's claimed attribution stands" — otherwise a vague label would undermine trust rather than support it. Having the exact copy locked in planning made the implementation straightforward: the strings were copied verbatim into constants.

**One way implementation diverged from the spec:** The planning document specified `GET /log` as a simple endpoint returning a flat JSON array. During implementation, an optional `?limit=` query parameter was added and the results were sorted newest-first. This made testing and manual auditing much easier — when verifying an appeal round-trip, you want to see the most recent events at the top, not scroll to the end of a growing list. The change did not complicate the API surface and is backward-compatible (the default behavior without a `limit` parameter matches the original spec).

---

## AI Usage

**Instance 1 — Flask app skeleton and Groq signal (Milestone 3)**

Claude was provided with the detection signals specification, architecture diagram, and API contract. It generated the complete `app.py` with Flask setup, SQLite initialization, `POST /submit`, and `analyze_with_groq()`. The Groq system prompt was reviewed and kept mostly as generated — it requests a JSON-only response which is essential for reliable parsing. The error-handling fallback (returning `score=0.5` with a reasoning string on any API failure) was Claude's suggestion and was retained because it prevents the endpoint from crashing when Groq is unavailable, a real production concern.

**Instance 2 — Stylometric heuristics and confidence scoring (Milestone 4)**

Claude was provided with the normalization thresholds table and the uncertainty representation section from the planning document. It generated `compute_stylometric_score()` with the `_normalize()` helper and `compute_confidence()`. The output was tested against four deliberately chosen inputs — clearly AI, clearly human, borderline formal, and lightly edited AI — and verified that scores varied meaningfully. Claude's decision to filter common stop words from the type-token ratio calculation was kept because it makes the metric more discriminating for vocabulary diversity; counting "the" and "a" as tokens would dampen the signal.

**Instance 3 — Production layer (Milestone 5)**

Claude was provided with the exact label text for all three variants and the appeals workflow specification. It generated `generate_label()`, `POST /appeal`, and the database migration logic. All three label variants were verified by submitting different types of text. The `_migrate_db()` approach — using `PRAGMA table_info` to check for existing columns before issuing `ALTER TABLE` — was Claude's implementation and was retained because it handles both fresh databases and upgrades from earlier milestone schemas cleanly, without requiring a version table or destructive reset.
