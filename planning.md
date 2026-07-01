# Provenance Guard - Planning Document

## Architecture Narrative

A piece of text enters the system through `POST /submit`. The rate limiter checks if the creator has exceeded their quota. If allowed, the text flows through two independent detection signals simultaneously: (1) an LLM-based semantic analysis using Groq's Llama model that evaluates stylistic coherence, voice, and AI-typical patterns, and (2) a stylometric heuristic engine that computes sentence length variance, type-token ratio, and punctuation density — structural properties where human and AI writing diverge. Both signals return scores between 0.0 (confidently human) and 1.0 (confidently AI). These scores feed into a weighted combiner that produces a final confidence score. The score maps to one of three transparency label variants — "Likely AI-generated," "Uncertain origin," or "Likely human-written" — and the full result (content_id, attribution, confidence, label, both raw signal scores) is written to the structured audit log before the response is returned to the platform.

If a creator contests a classification, they submit `POST /appeal` with their content_id and reasoning. The system locates the original submission, updates its status to "under_review," logs the appeal alongside the original decision, and returns confirmation. No automated re-classification occurs; the appeal queue is designed for eventual human review.

---

## Detection Signals

### Signal 1: LLM-Based Semantic Analysis (Groq)

**What it measures:** Holistic assessment of whether text reads as human or AI-generated, considering narrative voice, emotional authenticity, natural variation in sentence rhythm, personal idiosyncrasies, and semantic coherence patterns typical of language models.

**Why this property differs:** Human writing carries irregular cadence, unexpected word choices, personal anecdotes, and emotional texture. AI text, even when well-prompted, tends toward uniformity in tone, avoids extreme specificity unless instructed, and lacks genuine lived-experience grounding.

**Output format:** A float between 0.0 (confidently human) and 1.0 (confidently AI), extracted from a structured JSON response from the Groq API.

**Blind spots:**
- Highly formal human writing (academic papers, technical documentation) may score as AI-like due to structural regularity
- Non-native English speakers may produce text with reduced idiomatic variation that resembles AI output
- AI prompted to mimic specific authors or inject "imperfections" can evade detection
- Very short texts (<50 words) provide insufficient signal

**Implementation:** Send text to `llama-3.3-70b-versatile` via Groq with a system prompt requesting a JSON response containing `score` (0.0-1.0) and `reasoning` (brief string). Parse and validate the score falls in range.

---

### Signal 2: Stylometric Heuristic Analysis (Pure Python)

**What it measures:** Three structural properties computed directly from text:
1. **Sentence length variance** (coefficient of variation of sentence word counts)
2. **Type-token ratio** (unique words ÷ total words, measuring vocabulary diversity)
3. **Punctuation density** (punctuation characters ÷ total characters)

**Why these properties differ:** AI-generated text tends to produce more uniform sentence lengths (lower variance), uses a more restricted vocabulary with higher repetition (lower type-token ratio), and deploys punctuation more conservatively and regularly (lower density). Human writing exhibits more structural variability across all three dimensions.

**Output format:** A float between 0.0 and 1.0, computed by:
1. Normalize each metric to a 0-1 scale (where 1 = "looks AI-like")
2. Average the three normalized metrics

**Blind spots:**
- Poetry and stylized prose intentionally use repetition and constrained structures — will score as AI-like
- Highly edited professional writing may have uniform sentence lengths
- Stream-of-consciousness writing with minimal punctuation will register oddly on punctuation density
- Very short texts produce unreliable statistical measures
- Some AI models are now deliberately fine-tuned to vary sentence structure

**Normalization thresholds (derived from empirical observation):**

| Metric | Strongly Human | Strongly AI |
|--------|---------------|-------------|
| Sentence length CV | ≥ 0.7 | ≤ 0.3 |
| Type-token ratio | ≥ 0.75 | ≤ 0.45 |
| Punctuation density | ≥ 0.04 | ≤ 0.015 |

---

## Uncertainty Representation

### What does a confidence score mean?

**0.0–0.30: Likely human-written**
Both signals independently suggest human origin. The system is confident enough to display the "Likely human-written" label.

**0.31–0.69: Uncertain origin**
The signals conflict, or both are in mid-range. The system acknowledges it cannot determine origin with confidence. The "Uncertain origin" label is shown.

**0.70–1.0: Likely AI-generated**
Both signals independently suggest AI origin. The system is confident enough to display the "Likely AI-generated" label.

### Why asymmetric thresholds?

The uncertain zone (0.31–0.69) is wider than the confident zones because false positives — labeling human work as AI — cause more harm on a creative platform than false negatives. A human creator wrongly labeled as AI faces credibility damage. By requiring stronger consensus for an AI verdict, the system errs toward protecting human creators.

### Combining signals

Weighted average with configurable weights:
```python
final_score = (llm_signal_score × 0.55) + (stylometric_signal_score × 0.45)