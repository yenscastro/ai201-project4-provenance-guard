import json
import math
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from groq import Groq

load_dotenv()

# ---------------------------------------------------------------------------
# App & rate-limiter setup
# ---------------------------------------------------------------------------

app = Flask(__name__)

limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[],          # limits declared per-route, not globally
    storage_uri="memory://",
)

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

DB_PATH = "provenance_guard.db"


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                content_id        TEXT NOT NULL,
                creator_id        TEXT NOT NULL,
                timestamp         TEXT NOT NULL,
                event_type        TEXT NOT NULL,
                text_content      TEXT,
                llm_score         REAL,
                stylometric_score REAL,
                confidence        REAL,
                attribution       TEXT,
                label_text        TEXT,
                status            TEXT DEFAULT 'classified',
                appeal_reasoning  TEXT,
                appeal_timestamp  TEXT
            )
            """
        )
        conn.commit()
    _migrate_db()


def _migrate_db():
    """Add columns introduced after the M3 schema without dropping existing data."""
    new_columns = [
        ("appeal_reasoning", "TEXT"),
        ("appeal_timestamp", "TEXT"),
    ]
    with get_db() as conn:
        existing = {
            row[1]
            for row in conn.execute("PRAGMA table_info(audit_log)").fetchall()
        }
        for col_name, col_type in new_columns:
            if col_name not in existing:
                conn.execute(
                    f"ALTER TABLE audit_log ADD COLUMN {col_name} {col_type}"
                )
        conn.commit()


def log_submission(
    *,
    content_id: str,
    creator_id: str,
    text_content: str,
    llm_score: float,
    stylometric_score: float,
    confidence: float,
    attribution: str,
    label_text: str,
):
    timestamp = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO audit_log
                (content_id, creator_id, timestamp, event_type,
                 text_content, llm_score, stylometric_score,
                 confidence, attribution, label_text, status)
            VALUES (?, ?, ?, 'submission', ?, ?, ?, ?, ?, ?, 'classified')
            """,
            (
                content_id,
                creator_id,
                timestamp,
                text_content,
                llm_score,
                stylometric_score,
                confidence,
                attribution,
                label_text,
            ),
        )
        conn.commit()


def log_appeal(
    *,
    content_id: str,
    creator_id: str,
    attribution: str,
    confidence: float,
    llm_score: float,
    stylometric_score: float,
    label_text: str,
    appeal_reasoning: str,
):
    appeal_timestamp = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO audit_log
                (content_id, creator_id, timestamp, event_type,
                 attribution, confidence, llm_score, stylometric_score,
                 label_text, status, appeal_reasoning, appeal_timestamp)
            VALUES (?, ?, ?, 'appeal', ?, ?, ?, ?, ?, 'under_review', ?, ?)
            """,
            (
                content_id,
                creator_id,
                appeal_timestamp,
                attribution,
                confidence,
                llm_score,
                stylometric_score,
                label_text,
                appeal_reasoning,
                appeal_timestamp,
            ),
        )
        # Mark the original submission row(s) as under_review
        conn.execute(
            """
            UPDATE audit_log
               SET status = 'under_review'
             WHERE content_id = ? AND event_type = 'submission'
            """,
            (content_id,),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Signal 1: Groq LLM semantic analysis
# ---------------------------------------------------------------------------

GROQ_SYSTEM_PROMPT = (
    "You are an AI text detection expert. Analyze the following text and determine "
    "if it was likely written by a human or generated by AI. Consider factors like: "
    "natural variation in sentence structure, personal voice, idiosyncrasies, emotional "
    "authenticity, and typical AI patterns like uniform sentence length or generic "
    "phrasing. Return ONLY a valid JSON object with two fields: 'score' (a number from "
    "0.0 for definitely human to 1.0 for definitely AI) and 'reasoning' (a brief string "
    "explaining your assessment). Do not include any other text or markdown formatting."
)


def analyze_with_groq(text: str) -> dict:
    """Return {'score': float 0-1, 'reasoning': str} via Groq LLM."""
    try:
        client = Groq(api_key=os.environ.get("GROQ_API_KEY"))
        chat_completion = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": GROQ_SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            temperature=0.0,
        )
        raw = chat_completion.choices[0].message.content.strip()
        result = json.loads(raw)

        score = float(result["score"])
        if not (0.0 <= score <= 1.0):
            raise ValueError(f"score {score} out of range [0.0, 1.0]")

        return {"score": score, "reasoning": str(result.get("reasoning", ""))}

    except Exception as exc:
        return {
            "score": 0.5,
            "reasoning": f"Analysis unavailable due to error: {exc}",
        }


# ---------------------------------------------------------------------------
# Signal 2: Stylometric heuristic analysis
# ---------------------------------------------------------------------------

_STOP_WORDS = {"a", "an", "the", "is", "it", "of", "to", "in", "and"}
_PUNCT_CHARS = set(".,!?;:—\"'")


def _normalize(value: float, human_end: float, ai_end: float) -> float:
    """Map value onto [0, 1] where 0 = strongly human, 1 = strongly AI."""
    if human_end == ai_end:
        return 0.5
    lo, hi = min(human_end, ai_end), max(human_end, ai_end)
    clamped = max(lo, min(hi, value))
    ratio = (clamped - lo) / (hi - lo)
    return ratio if human_end < ai_end else 1.0 - ratio


def compute_stylometric_score(text: str) -> float:
    """Return 0.0 (human-like) → 1.0 (AI-like) from three structural metrics."""
    if not text or not text.strip():
        return 0.5

    raw_sentences = re.split(r"[.!?]+(?:\s+|$)", text.strip())
    sentences = [s.strip() for s in raw_sentences if s.strip()]

    if len(sentences) >= 2:
        lengths = [len(s.split()) for s in sentences]
        mean_len = sum(lengths) / len(lengths)
        if mean_len == 0:
            cv = 0.0
        else:
            variance = sum((l - mean_len) ** 2 for l in lengths) / len(lengths)
            cv = math.sqrt(variance) / mean_len
    else:
        cv = 0.0

    norm_cv = _normalize(cv, human_end=0.7, ai_end=0.3)

    all_words = re.findall(r"\b[a-zA-Z']+\b", text.lower())
    content_words = [w for w in all_words if w not in _STOP_WORDS and len(w) >= 3]

    if not content_words:
        norm_ttr = 0.5
    else:
        ttr = len(set(content_words)) / len(content_words)
        norm_ttr = _normalize(ttr, human_end=0.75, ai_end=0.45)

    total_chars = len(text)
    if total_chars == 0:
        norm_punct = 0.5
    else:
        punct_count = sum(1 for ch in text if ch in _PUNCT_CHARS)
        density = punct_count / total_chars
        norm_punct = _normalize(density, human_end=0.04, ai_end=0.015)

    return round((norm_cv + norm_ttr + norm_punct) / 3.0, 4)


# ---------------------------------------------------------------------------
# Confidence scoring & attribution
# ---------------------------------------------------------------------------

_LLM_WEIGHT = 0.55
_STYLO_WEIGHT = 0.45


def compute_confidence(llm_score: float, stylo_score: float) -> float:
    """Weighted average of the two signals, clamped to [0.0, 1.0]."""
    raw = (llm_score * _LLM_WEIGHT) + (stylo_score * _STYLO_WEIGHT)
    return round(max(0.0, min(1.0, raw)), 4)


def get_attribution(confidence: float) -> str:
    if confidence <= 0.30:
        return "likely_human"
    if confidence <= 0.69:
        return "uncertain"
    return "likely_ai"


# ---------------------------------------------------------------------------
# Transparency labels  — text must match the design spec exactly
# ---------------------------------------------------------------------------

_LABEL_AI = """\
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
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"""

_LABEL_UNCERTAIN = """\
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📋 Content Attribution Notice

We could not determine with confidence whether
this content was human-written or AI-generated.

Confidence: Low

Our analysis produced mixed or inconclusive signals.
The creator's claimed attribution stands. We
recommend readers use their own judgment.

Was this classification incorrect? You can appeal.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"""

_LABEL_HUMAN = """\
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
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"""


def generate_label(confidence: float) -> str:
    if confidence <= 0.30:
        return _LABEL_HUMAN
    if confidence <= 0.69:
        return _LABEL_UNCERTAIN
    return _LABEL_AI


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "Provenance Guard"}), 200


@app.route("/submit", methods=["POST"])
@limiter.limit("10 per minute;100 per day")
def submit():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON"}), 400

    text = data.get("text", "").strip()
    creator_id = data.get("creator_id", "").strip()

    if not text:
        return jsonify({"error": "'text' is required and must not be empty"}), 400
    if not creator_id:
        return jsonify({"error": "'creator_id' is required"}), 400
    if len(text) > 10_000:
        return jsonify({"error": "'text' must not exceed 10,000 characters"}), 400

    content_id = str(uuid.uuid4())

    groq_result = analyze_with_groq(text)
    llm_score = groq_result["score"]

    stylometric_score = compute_stylometric_score(text)
    confidence = compute_confidence(llm_score, stylometric_score)
    attribution = get_attribution(confidence)
    label_text = generate_label(confidence)

    log_submission(
        content_id=content_id,
        creator_id=creator_id,
        text_content=text,
        llm_score=llm_score,
        stylometric_score=stylometric_score,
        confidence=confidence,
        attribution=attribution,
        label_text=label_text,
    )

    return jsonify(
        {
            "content_id": content_id,
            "attribution": attribution,
            "confidence": confidence,
            "label": label_text,
            "signals": {
                "llm_score": llm_score,
                "stylometric_score": stylometric_score,
            },
        }
    ), 200


@app.route("/appeal", methods=["POST"])
def appeal():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON"}), 400

    content_id = data.get("content_id", "").strip()
    creator_reasoning = data.get("creator_reasoning", "").strip()

    if not content_id:
        return jsonify({"error": "'content_id' is required"}), 400
    if not creator_reasoning:
        return jsonify({"error": "'creator_reasoning' is required"}), 400

    with get_db() as conn:
        row = conn.execute(
            """
            SELECT creator_id, attribution, confidence,
                   llm_score, stylometric_score, label_text
              FROM audit_log
             WHERE content_id = ? AND event_type = 'submission'
             LIMIT 1
            """,
            (content_id,),
        ).fetchone()

    if row is None:
        return jsonify({"error": "Content ID not found."}), 404

    log_appeal(
        content_id=content_id,
        creator_id=row["creator_id"],
        attribution=row["attribution"],
        confidence=row["confidence"],
        llm_score=row["llm_score"],
        stylometric_score=row["stylometric_score"],
        label_text=row["label_text"],
        appeal_reasoning=creator_reasoning,
    )

    return jsonify(
        {
            "content_id": content_id,
            "status": "under_review",
            "message": "Appeal received. A human reviewer will evaluate this classification.",
        }
    ), 200


@app.route("/log", methods=["GET"])
def get_log():
    limit = request.args.get("limit", 20, type=int)
    limit = min(max(limit, 1), 200)

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, content_id, creator_id, timestamp, event_type,
                   llm_score, stylometric_score, confidence, attribution,
                   label_text, status, appeal_reasoning, appeal_timestamp
              FROM audit_log
             ORDER BY id DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()

    return jsonify([dict(row) for row in rows]), 200


# ---------------------------------------------------------------------------
# Development self-test
# ---------------------------------------------------------------------------

_TEST_CASES = [
    (
        "clearly_ai",
        "Artificial intelligence represents a transformative paradigm shift in modern "
        "society. It is important to note that while the benefits of AI are numerous, "
        "it is equally essential to consider the ethical implications. Furthermore, "
        "stakeholders across various sectors must collaborate to ensure responsible "
        "deployment.",
    ),
    (
        "clearly_human",
        "ok so i finally tried that new ramen place downtown and honestly? underwhelming. "
        "the broth was fine but they put WAY too much sodium in it and i was thirsty for "
        "like three hours after. my friend got the spicy version and said it was better. "
        "probably won't go back unless someone drags me there",
    ),
    (
        "borderline_formal",
        "The relationship between monetary policy and asset price inflation has been "
        "extensively studied in the literature. Central banks face a fundamental tension "
        "between their mandate for price stability and the unintended consequences of "
        "prolonged low interest rates on equity and real estate valuations.",
    ),
    (
        "borderline_edited_ai",
        "I've been thinking a lot about remote work lately. There are genuine tradeoffs "
        "— flexibility and no commute on one side, isolation and blurred work-life "
        "boundaries on the other. Studies show productivity varies widely by individual "
        "and role type.",
    ),
]


def _run_self_test():
    print("\n" + "=" * 64)
    print("  Provenance Guard — Milestone 5 self-test")
    print("=" * 64)
    for case_label, text in _TEST_CASES:
        stylo = compute_stylometric_score(text)
        confidence = compute_confidence(0.5, stylo)   # LLM held neutral
        attribution = get_attribution(confidence)
        label = generate_label(confidence)
        # Use the last line (the border) to confirm the correct variant was selected
        # without printing the emoji that Windows cp1252 consoles can't encode.
        variant_line = label.splitlines()[3].strip()   # e.g. "Our analysis suggests..."
        print(
            f"\n[{case_label}]\n"
            f"  stylo_score : {stylo:.4f}\n"
            f"  confidence  : {confidence:.4f}  (LLM held at 0.5)\n"
            f"  attribution : {attribution}\n"
            f"  label opens : {variant_line}"
        )
    print()
    # Verify all three label variants are reachable
    variants = {get_attribution(s) for s, _ in [(0.1, None), (0.5, None), (0.9, None)]}
    assert variants == {"likely_human", "uncertain", "likely_ai"}, "Label variant gap!"
    print("  All three label variants reachable")
    print("=" * 64 + "\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()
    _run_self_test()
    app.run(debug=True)
