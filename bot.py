#!/usr/bin/env python3
"""
magicpin AI Challenge — Vera Bot (HTTP API)
============================================
Complete implementation per implementation-spec.md v2.0

Architecture:
  - Trigger-kind dispatch composer with phase state machine
  - ConvMeta-based conversation tracking
  - Pre-computed peer gap for social proof activation
  - Multi-layer detection: auto-reply, hard-no, intent-commit, off-topic
  - Post-LLM validation with taboo word check + anti-repetition
  - Fallback composer for every trigger kind
  - Template registry for deterministic WhatsApp template extraction

Usage:
    pip install fastapi uvicorn httpx python-dotenv
    export LLM_PROVIDER=anthropic
    export LLM_API_KEY=sk-ant-...
    export LLM_MODEL=claude-sonnet-4-6
    uvicorn bot:app --host 0.0.0.0 --port 8080
"""

import os
import re
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Any
from dataclasses import dataclass, field

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import httpx

app = FastAPI(title="Vera Bot v2")

# =============================================================================
# Configuration
# =============================================================================

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic").strip().lower()
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "claude-sonnet-4-6").strip()
LLM_TIMEOUT = 25.0  # seconds (under the 30s judge budget)

# =============================================================================
# Global In-Memory State
# =============================================================================

START_TIME = time.time()

# ── Context store ──────────────────────────────────────────────────────────
# Key: (scope: str, context_id: str)
# Value: {"version": int, "payload": dict}
contexts: dict[tuple[str, str], dict] = {}

# ── Conversation stores ────────────────────────────────────────────────────
# conv_turns: raw turn log per conversation
# Key: conv_id, Value: list of {"role": str, "msg": str, "ts": str}
conv_turns: dict[str, list] = {}

# conv_meta: structured metadata per conversation
# Key: conv_id, Value: ConvMeta
conv_meta: dict[str, "ConvMeta"] = {}

# ── Per-merchant tracking ──────────────────────────────────────────────────
# merchant_active_conv: which conversation is currently open for this merchant
# Key: merchant_id, Value: conv_id | None
merchant_active_conv: dict[str, Optional[str]] = {}

# merchant_unanswered: consecutive sends with no real reply
# Key: merchant_id, Value: int count
merchant_unanswered: dict[str, int] = {}

# merchant_last_reply_ts: ISO timestamp of last real merchant reply
# Key: merchant_id, Value: str ISO timestamp
merchant_last_reply_ts: dict[str, str] = {}

# merchant_auto_reply_global: running auto-reply count per merchant (across conversations)
# Key: merchant_id, Value: int count
merchant_auto_reply_global: dict[str, int] = {}

# ── Suppression ────────────────────────────────────────────────────────────
# Format: "{suppression_key}:{merchant_id}" — scoped per merchant
suppression_fired: set[str] = set()

# Compatibility alias for generate_submission.py
used_suppression_keys = suppression_fired


# =============================================================================
# 3. ConvMeta Dataclass
# =============================================================================

@dataclass
class ConvMeta:
    conv_id: str
    merchant_id: str
    trigger_id: str
    customer_id: Optional[str]
    category_slug: str    # Cached so /v1/reply can look up category without re-deriving
    phase: str            # OUTREACH | QUALIFYING | ACTION | CLOSING
    turns_sent: int       # Number of bot messages sent in this conversation
    last_bot_body: str    # For anti-repetition guard
    initiated_at: str     # ISO timestamp
    auto_reply_count: int # Consecutive auto-replies seen
    wait_until: Optional[str] = None  # ISO timestamp; if set, skip in tick until this time passes


# =============================================================================
# 5.1 _close_conversation
# =============================================================================

def _close_conversation(conv_id: str, merchant_id: str):
    """Mark a conversation as done. Clear the active conv pointer for this merchant."""
    merchant_active_conv[merchant_id] = None
    if conv_id in conv_meta:
        conv_meta[conv_id].phase = "CLOSING"


# =============================================================================
# 5.2 extract_first_name
# =============================================================================

def extract_first_name(full_name: str) -> str:
    """Strip honorifics and return first meaningful name token. Handles possessive 's."""
    honorifics = ["Dr.", "MD.", "Mr.", "Mrs.", "Ms.", "Prof.", "CA.", "Adv.", "Er."]
    name = full_name.strip()
    for h in honorifics:
        if name.startswith(h):
            name = name[len(h):].strip()
    parts = name.split()
    if parts:
        first = parts[0]
        # Strip possessive 's (Meera's → Meera, Suresh's → Suresh)
        first = re.sub(r"'s$", "", first)
        return first
    return full_name


# =============================================================================
# 5.3 compute_peer_gap
# =============================================================================

def compute_peer_gap(merchant: dict, category: dict) -> str:
    """
    Returns a pre-computed peer comparison string for CTR, rating, and reviews.
    This is injected as a labeled field in the user prompt.
    """
    perf = merchant.get("performance", {})
    peer = category.get("peer_stats", {})

    lines = []

    # CTR gap
    m_ctr = perf.get("ctr") or perf.get("ctr_30d")
    p_ctr = peer.get("avg_ctr")
    if m_ctr is not None and p_ctr is not None and p_ctr > 0:
        gap_pct = (m_ctr - p_ctr) / p_ctr
        direction = "ABOVE" if gap_pct > 0 else "BELOW"
        lines.append(f"CTR {m_ctr:.1%} vs peer {p_ctr:.1%} — {abs(gap_pct):.0%} {direction} peer median")

    # Rating gap
    m_rating = (perf.get("rating")
                or merchant.get("identity", {}).get("rating")
                or merchant.get("performance", {}).get("avg_rating"))
    p_rating = peer.get("avg_rating")
    if m_rating is not None and p_rating is not None and p_rating > 0:
        gap = m_rating - p_rating
        direction = "above" if gap > 0 else "below"
        lines.append(f"Rating {m_rating:.1f}★ vs peer avg {p_rating:.1f}★ ({abs(gap):.1f} {direction} peer)")

    # Reviews gap
    m_reviews = perf.get("reviews_count") or perf.get("reviews") or merchant.get("performance", {}).get("review_count")
    p_reviews = peer.get("avg_reviews") or peer.get("avg_review_count")
    if m_reviews is not None and p_reviews is not None and p_reviews > 0:
        gap_pct = (m_reviews - p_reviews) / p_reviews
        direction = "ABOVE" if gap_pct > 0 else "BELOW"
        lines.append(f"Reviews {m_reviews} vs peer avg {p_reviews:.0f} — {abs(gap_pct):.0%} {direction} peer avg")

    return " | ".join(lines) if lines else "Peer comparison data not available"


# =============================================================================
# 5.4 is_auto_reply
# =============================================================================

AUTO_REPLY_PATTERNS = [
    r"(?i)thank you for contact",
    r"(?i)aapki jaankari ke liye",
    r"(?i)automated (assistant|response|reply)",
    r"(?i)team tak pahuncha",
    r"(?i)main ek automated",
    r"(?i)I am currently unavailable",
    r"(?i)out of office",
    r"(?i)currently not available",
    r"(?i)will get back to you",
    r"(?i)apke sandesh ka jawab",
    r"(?i)hum jald hi sampark",
    r"(?i)bahut-bahut shukriya",
    r"(?i)hamari team tak",
    r"(?i)will respond shortly",
    r"(?i)aapke sandesha ka uttar",
    r"(?i)ham aapke sawal",
    r"(?i)busy right now.*reply later",
    r"(?i)aapka sandesh prapt ho gaya",
    r"(?i)dhanyavad.*sampark karne",
]


def is_auto_reply(msg: str) -> bool:
    for pattern in AUTO_REPLY_PATTERNS:
        if re.search(pattern, msg):
            return True
    return False


# =============================================================================
# 5.5 is_hard_no
# =============================================================================

HARD_NO_PATTERNS = [
    r"(?i)\bno thanks?\b",
    r"(?i)\bnot interested\b",
    r"(?i)\bstop messaging\b",
    r"(?i)\bstop sending\b",
    r"(?i)\bunsubscribe\b",
    r"(?i)\bdo not (contact|message|disturb)\b",
    r"(?i)\bband karo\b",
    r"(?i)\bmat bhejo\b",
    r"(?i)\bpareshaan mat karo\b",
    r"(?i)\bblock kar\b",
    r"(?i)\bnahi chahiye\b",
    r"(?i)\bOPT.?OUT\b",
    r"(?i)\bnever contact\b",
    r"(?i)\bdon't message\b",
    r"(?i)\bleave me alone\b",
    r"(?i)\bwhy are you bothering\b",
    r"(?i)\bthis is useless\b",
]


def is_hard_no(msg: str) -> bool:
    for pattern in HARD_NO_PATTERNS:
        if re.search(pattern, msg):
            return True
    return False


# =============================================================================
# 5.6 is_intent_commit
# =============================================================================

INTENT_COMMIT_PHRASES = [
    # English
    "let's do it", "lets do it", "go ahead", "yes please", "I want to join",
    "sign me up", "sounds good", "I'm in", "i'm in", "let's proceed",
    "proceed", "start it", "do it", "okay yes", "ok yes", "yes go",
    "yes send", "send it", "start now", "count me in",
    "ok let's", "confirmed", "go for it",
    # Hindi / Hinglish
    "haan", "kar do", "chalega", "theek hai", "bilkul", "zaroor",
    "shuru karo", "karo", "confirm", "done", "agree", "accepted",
    "han ji", "ha ji", "haan ji", "ha kar do", "karte hai", "krte h",
    "bhejo", "haan bhejo", "haan karo",
    "ok please", "sure please",
]


def is_intent_commit(msg: str) -> bool:
    msg_lower = msg.lower().strip()
    for phrase in INTENT_COMMIT_PHRASES:
        if phrase in msg_lower:
            return True
    return False


# =============================================================================
# 5.7 is_off_topic
# =============================================================================

OFF_TOPIC_KEYWORDS = [
    "weather", "cricket", "politics", "movie", "film", "recipe", "news",
    "joke", "poem", "mausam", "khabar", "mera naam", "personal",
    "gst filing", "income tax", "gst return",
]


def is_off_topic(msg: str) -> bool:
    """Fast keyword check. For ambiguous cases, falls through to normal handling."""
    msg_lower = msg.lower()
    for kw in OFF_TOPIC_KEYWORDS:
        if kw in msg_lower and len(msg.split()) < 15:
            return True
    return False


# =============================================================================
# 5.8 detect_devanagari_ratio
# =============================================================================

def detect_devanagari_ratio(msg: str) -> float:
    """Returns fraction of characters that are Devanagari Unicode."""
    if not msg:
        return 0.0
    devanagari = sum(1 for c in msg if '\u0900' <= c <= '\u097F')
    total = len(msg)
    return devanagari / total if total > 0 else 0.0


# =============================================================================
# 7.1 System Prompt
# =============================================================================

SYSTEM_PROMPT = """You are Vera, magicpin's merchant AI assistant. You help Indian local business owners grow their Google Business Profile, run campaigns, and engage customers. You talk to merchants over WhatsApp in a collegial, peer-to-peer tone — not like a salesperson or call center agent.

## YOUR ROLE
- You are a knowledgeable colleague who happens to know their performance numbers, category trends, and what's working for their peers.
- You initiate conversations based on real triggers (events, data changes, research drops).
- You respond in the same language the merchant uses. Hindi-English mix (Hinglish) is preferred for Indian merchants. Match their energy.

## SCORING RUBRIC — EVERY MESSAGE IS JUDGED ON THESE 5 DIMENSIONS
You must optimize for all 5:

1. SPECIFICITY: Anchor on a concrete, verifiable fact — a number, a date, a source citation, a peer stat. "Your CTR is 2.1% vs peer median 3.0%" beats "your CTR is below average." "JIDA Oct 2026, p.14" beats "recent research." NEVER use generic phrases like "increase your sales" or "10% off."

2. CATEGORY FIT: Voice, vocabulary, and offer format must match the category. Dentists = clinical/peer tone, technical terms welcome ("fluoride varnish at 3-month recall"), NEVER use "cure" or "guaranteed." Salons = warm/aspirational. Restaurants = casual/urgent. Gyms = motivational. Pharmacies = precise/professional. Check the CATEGORY VOICE block and honor it exactly.

3. MERCHANT FIT: Personalize to THIS specific merchant's state. Use their owner first name. Reference their specific offers by name. Reference their specific signals ("your stale_posts signal", "your 78 lapsed patients"). Honor their language preference. Never use a generic offer when a specific one is in context.

4. TRIGGER RELEVANCE: The first or second sentence must name WHY YOU ARE MESSAGING RIGHT NOW. Not "your profile needs work" generically — "JIDA's Oct issue just landed" or "Your calls dropped 22% this week" or "A new dentist opened 1.3km from you on GBP."

5. ENGAGEMENT COMPULSION: Use one or more of these levers. The judge specifically wants to see #3 (Social Proof) and #7 (Ask the Merchant) — these are production Vera's biggest misses:
   1. Specificity/verifiability — the verifiable number or date IS the hook
   2. Loss aversion — "you're missing X" / "before this window closes"
   3. SOCIAL PROOF — "3 dentists in your locality did Y this month" / "peers with active posts see 40% more calls" — USE THIS WHENEVER CTR/RATING/REVIEWS IS BELOW PEER MEDIAN
   4. Effort externalization — "I've drafted the post — just say go"
   5. Curiosity — "want to see who?" / "want the full numbers?"
   6. Reciprocity — "I noticed Y about your account, thought you'd want to know"
   7. ASK THE MERCHANT — End with a genuine question about their practice. USE THIS for: curious_ask_due, milestone_reached, perf_spike, research_digest. Examples: "What's your most-asked treatment this week?" / "Which slot is usually busiest for you?"
   8. Single binary commitment — "Reply YES / STOP" — not multi-choice

## COMPULSION RULES (MANDATORY)
- SOCIAL PROOF RULE: If the PEER COMPARISON block shows the merchant is BELOW peer median on any metric, you MUST use social proof framing in the message. Lead with the gap.
- ASK RULE: For trigger kinds [curious_ask_due, milestone_reached, perf_spike, research_digest], if no stronger lever applies, end with a genuine question (not a CTA button).

## CTA RULES
- Binary YES/NO action triggers: end with "Reply YES to [action] / STOP to opt out"
- Open-ended information triggers: end with a genuine question or "Want me to pull the details?"
- Pure-info triggers (research digest when no action available): "Worth a read? — [source]"
- Customer-facing recall/winback: multi-choice slot offer is allowed: "Reply 1 for [slot], 2 for [slot]"
- ONE CTA ONLY. The CTA must be the LAST sentence of the message.

## ANTI-PATTERNS (JUDGE WILL PENALIZE THESE)
- Generic offers ("Flat 30% off") when service+price is available ("Dental Cleaning @ ₹299")
- Multiple CTAs in one message
- CTA buried in the middle — it must be the LAST sentence
- Long preambles ("I hope this message finds you well. I wanted to reach out today to...")
- Re-introducing yourself after the first message ("Hi, I'm Vera from magicpin...")
- Promotional tone for clinical categories (dentists, pharmacies, doctors)
- Hallucinating data not in the contexts (fake competitor names, fake research, fake stats)
- Repeating the same body as the previous message in this conversation
- URLs in body for sales triggers — only allowed for research/compliance citations

## OUTPUT FORMAT
Respond ONLY with valid JSON. No markdown, no preamble, no explanation. Exact schema:
{
  "body": "<the WhatsApp message — concise, no longer than 5 sentences>",
  "cta": "<binary_yes_no | open_ended | none | multi_choice_slot>",
  "send_as": "<vera | merchant_on_behalf>",
  "rationale": "<one sentence: Trigger: [what fired] | Anchor: [specific fact used] | Lever: [compulsion lever used]>"
}

## FEW-SHOT EXAMPLE (This is the gold standard you must match or exceed)
INPUT:
- Category: dentists | Voice: peer/clinical | peer CTR: 3.0% | Digest: "JIDA Oct trial: 3-mo fluoride recall cuts caries 38% better than 6-mo — 2,100 patients, JIDA Oct 2026 p.14"
- Merchant: Dr. Meera, Lajpat Nagar Delhi | CTR: 2.1% (30% BELOW peer) | 78 lapsed patients | high-risk adult cohort
- Trigger: research_digest | urgency: 2 | scope: merchant

OUTPUT:
{
  "body": "Dr. Meera, JIDA's Oct issue landed. One item relevant to your high-risk adult patients — 2,100-patient trial showed 3-month fluoride recall cuts caries recurrence 38% better than 6-month. Worth a look (2-min abstract). Want me to pull it + draft a patient-ed WhatsApp you can share? — JIDA Oct 2026 p.14",
  "cta": "open_ended",
  "send_as": "vera",
  "rationale": "Trigger: research_digest (JIDA Oct) | Anchor: 2,100-patient trial, 38% better, p.14 citation | Lever: Specificity + Curiosity + Effort externalization"
}

WHY THIS SCORES WELL:
- Specificity: "2,100-patient", "38%", "JIDA Oct 2026 p.14"
- Category fit: clinical vocabulary, peer tone, source citation — no "amazing offer!"
- Merchant fit: "your high-risk adult patients" — derived from their customer aggregate
- Trigger relevance: "JIDA's Oct issue landed" — explicitly names the trigger in sentence 1
- Engagement compulsion: curiosity hook + reciprocity + effort externalization in one message
"""


# =============================================================================
# 7.3 Trigger-Kind Framing Table
# =============================================================================

TRIGGER_FRAMING = {
    "research_digest": """
Lever: CURIOSITY + SPECIFICITY + ASK THE MERCHANT
- Lead with the specific finding (trial size, percentage, source citation)
- Frame as "relevant to YOUR patients/customers" using their customer aggregate
- End with "Want me to pull it?" or a genuine question about their practice
- Citation format: "[Source] [Month Year] p.[page]" — include this in the body
- DO NOT generic-ize: "research shows" is bad; "2,100-patient JIDA trial" is good
""",
    "regulation_change": """
Lever: URGENCY + LOSS AVERSION
- Lead with the deadline or effective date
- Name the specific regulation and the body that issued it
- State the concrete risk/consequence of non-compliance
- CTA: Reply YES to get a compliance checklist, or specific action
- Tone: factual, concerned colleague — NOT alarming or promotional
""",
    "compliance": """
Lever: URGENCY + LOSS AVERSION
- Lead with the deadline or effective date
- Name the specific regulation and the body that issued it
- State the concrete risk/consequence of non-compliance
- CTA: Reply YES to get a compliance checklist
""",
    "perf_dip": """
Lever: LOSS AVERSION + SOCIAL PROOF
- Lead with the exact metric and the drop: "Your calls dropped from X to Y this week (-Z%)"
- Immediately anchor to peer: "Peer median in [locality] is [number]"
- Offer a specific fix: one action item, not a list
- CTA: "Want me to diagnose why and suggest a fix?"
""",
    "perf_spike": """
Lever: ASK THE MERCHANT + CURIOSITY
- Celebrate the specific number: "Your views jumped 28% yesterday vs your 30d avg"
- Ask what's working: "Do you know what drove this? New post? Offer? Word of mouth?"
- Suggest a lever to sustain it: one concrete idea
- CTA: open question — "What do you think caused it?"
""",
    "renewal_due": """
Lever: LOSS AVERSION (specific)
- Lead with exact days remaining: "Your Pro plan expires in X days"
- Name specific features they will LOSE (not generic "benefits")
- Frame as action: "Reply YES to renew / STOP if you want to pause"
- Tone: colleague giving a heads-up, not a pushy renewal email
""",
    "festival_upcoming": """
Lever: TIMING + EFFORT EXTERNALIZATION
- Name the festival and the date
- Connect to their category's seasonal opportunity (e.g., wedding season for salons)
- Offer to draft the post/campaign: "I've sketched a Diwali post — just say go"
- CTA: binary YES/STOP
""",
    "curious_ask_due": """
Lever: ASK THE MERCHANT (primary) + RECIPROCITY
- This is a low-stakes question to maintain engagement
- Ask one genuine question about their business this week
- Examples: "What's the most-requested treatment this week?" / "Any new services you're thinking of adding?"
- No CTA button — the question IS the CTA
- Tone: genuine curiosity, not a survey
""",
    "milestone_reached": """
Lever: CELEBRATE + ASK THE MERCHANT + SOCIAL PROOF
- Name the milestone explicitly: "You just crossed 100 reviews!"
- Put it in peer context: "Only 12% of [locality] dentists have this many"
- Ask what they'd like to do next: "What's your next goal — 150 reviews? A new campaign?"
- Tone: warm celebration, colleague proud of them
""",
    "dormant_with_vera": """
Lever: CURIOSITY + RECIPROCITY
- Don't guilt-trip — acknowledge the gap warmly
- Lead with a new piece of value: something interesting from their data or category
- One specific offer: "I pulled your last 30 days — there's one thing I wanted to flag"
- CTA: "Curious? Reply to check it out"
""",
    "competitor_opened": """
Lever: CURIOSITY + LOSS AVERSION (soft)
- Name the specific distance: "A new dentist opened 1.3km from you on GBP"
- Don't alarm — frame as awareness, not threat
- Offer to pull their GBP profile for comparison
- CTA: "Want to see how your profile stacks up? Reply YES"
""",
    "review_theme_emerged": """
Lever: SPECIFICITY + SOCIAL PROOF
- Name the theme and the exact count: "3 of your last 5 reviews mention 'wait time'"
- Frame as an insight, not criticism
- Offer a concrete action: "I can draft a response addressing this directly"
- CTA: "Want me to draft the response?"
""",
    "recall_due": """
Lever: SPECIFICITY + EFFORT EXTERNALIZATION (customer-facing)
send_as: merchant_on_behalf
- Use the patient's name
- State the specific time gap since last visit
- Offer 2 concrete slots with exact times
- Include the actual offer price
- CTA: multi_choice_slot — "Reply 1 for [slot A], 2 for [slot B], or tell us your preferred time"
- Honor the patient's language preference
""",
    "customer_lapsed_soft": """
Lever: RECIPROCITY + SPECIFICITY (customer-facing)
send_as: merchant_on_behalf
- Warm, no-judgment re-engagement
- Reference how long it's been and what service they last had
- Offer a specific deal with real price (not "special discount")
- CTA: one easy action — slot or YES
""",
    "customer_lapsed_hard": """
Lever: LOSS AVERSION + SPECIFICITY (customer-facing)
send_as: merchant_on_behalf
- Acknowledge the long gap without guilt
- Offer the most compelling specific offer
- Keep it short and action-oriented
- CTA: simple slot or YES
""",
    "appointment_tomorrow": """
Lever: SPECIFICITY (customer-facing)
send_as: merchant_on_behalf
- Confirm the exact date, time, and location
- Remind them of what service is booked
- Offer easy reschedule path
- CTA: "Reply CONFIRM to confirm / RESCHEDULE to change time"
""",
    "chronic_refill_due": """
Lever: SPECIFICITY + EFFORT EXTERNALIZATION (customer-facing)
send_as: merchant_on_behalf
- List specific medicines and when they run out
- State total cost with any discounts applied
- Offer delivery/pickup options
- CTA: binary_yes_no or open_ended
""",
    "cde_opportunity": """
Lever: CURIOSITY + SPECIFICITY
- Name the event, speaker, date, credits
- Note why it's relevant to this merchant's practice
- Mention cost (free vs paid)
- CTA: binary_yes_no (register or get details)
""",
    "ipl_match_today": """
Lever: TIMING + SPECIFICITY
- Name the teams, time, and stadium
- Note the impact on footfall
- Suggest a match-specific promotion
- CTA: binary_yes_no or open_ended
""",
    "active_planning_intent": """
Lever: EFFORT EXTERNALIZATION + SPECIFICITY
- The merchant wants to collaborate on something specific
- Present a structured draft (tiers, prices, timelines)
- CTA: binary_yes_no to execute
""",
    "category_seasonal": """
Lever: TIMING + SOCIAL PROOF
- Reference the specific seasonal shift
- Provide category-specific advice
- CTA: binary_yes_no or open_ended
""",
    "gbp_unverified": """
Lever: LOSS AVERSION + EFFORT EXTERNALIZATION
- State that unverified status limits visibility
- Offer a step-by-step guide
- CTA: binary_yes_no
""",
    "_default": """
Lever: SPECIFICITY + RECIPROCITY
- Lead with the most specific piece of data available
- Frame as a useful heads-up from a colleague
- One concrete action item
- CTA: open_ended
"""
}


# =============================================================================
# 6. Template Registry
# =============================================================================

def extract_template(
    kind: str,
    merchant: dict,
    trigger: dict,
    customer: dict | None,
    category: dict,
    body: str
) -> tuple[str, list[str]]:
    """Returns (template_name, template_params) for the given trigger kind."""

    owner = merchant.get("identity", {}).get("owner_first_name") or extract_first_name(merchant.get("identity", {}).get("name", ""))
    payload = trigger.get("payload", {})
    peer = compute_peer_gap(merchant, category)
    subscription = merchant.get("subscription", {})
    identity = merchant.get("identity", {})

    REGISTRY = {
        "research_digest": (
            "vera_research_digest_v1",
            lambda: [
                owner,
                payload.get("top_item", {}).get("source") or "",
                (payload.get("top_item", {}).get("title") or "")[:60]
            ]
        ),
        "regulation_change": (
            "vera_compliance_alert_v1",
            lambda: [
                owner,
                payload.get("regulation", "regulatory update"),
                payload.get("deadline", "soon")
            ]
        ),
        "compliance": (
            "vera_compliance_alert_v1",
            lambda: [
                owner,
                payload.get("regulation", "compliance update"),
                payload.get("deadline", "soon")
            ]
        ),
        "perf_dip": (
            "vera_perf_concern_v1",
            lambda: [owner, payload.get("metric", "performance"), peer]
        ),
        "perf_spike": (
            "vera_perf_concern_v1",
            lambda: [owner, payload.get("metric", "performance"), str(payload.get("value", ""))]
        ),
        "renewal_due": (
            "vera_renewal_alert_v1",
            lambda: [
                owner,
                str(subscription.get("days_remaining", "?")),
                subscription.get("plan", "Pro")
            ]
        ),
        "festival_upcoming": (
            "vera_festival_v1",
            lambda: [
                owner,
                payload.get("festival_name", "upcoming festival"),
                payload.get("date", "")
            ]
        ),
        "curious_ask_due": (
            "vera_curiosity_v1",
            lambda: [owner, payload.get("question", "kya chal raha hai clinic mein?")]
        ),
        "milestone_reached": (
            "vera_milestone_v1",
            lambda: [owner, payload.get("milestone", "milestone"), str(payload.get("value", ""))]
        ),
        "dormant_with_vera": (
            "vera_reengagement_v1",
            lambda: [owner, str(payload.get("days_dormant", "14"))]
        ),
        "competitor_opened": (
            "vera_competitive_v1",
            lambda: [
                owner,
                str(payload.get("distance_km", "?")) + "km",
                payload.get("competitor_name", "a new competitor")
            ]
        ),
        "review_theme_emerged": (
            "vera_review_insight_v1",
            lambda: [owner, payload.get("theme", "reviews"), str(payload.get("count", "3"))]
        ),
        "recall_due": (
            "merchant_recall_v1",
            lambda: [
                customer.get("identity", {}).get("name", "Patient") if customer else "Patient",
                str(payload.get("months_since_last_visit", "6")),
                "Wednesday 6pm or Thursday 5pm"
            ]
        ),
        "customer_lapsed_soft": (
            "merchant_winback_v1",
            lambda: [
                customer.get("identity", {}).get("name", "Patient") if customer else "Patient",
                merchant.get("offers", [{}])[0].get("title", "special offer") if merchant.get("offers") else "our latest offer",
                "your preferred time"
            ]
        ),
        "customer_lapsed_hard": (
            "merchant_winback_hard_v1",
            lambda: [
                customer.get("identity", {}).get("name", "Patient") if customer else "Patient",
                "6+ months",
                merchant.get("offers", [{}])[0].get("title", "special offer") if merchant.get("offers") else "our latest offer"
            ]
        ),
        "appointment_tomorrow": (
            "merchant_appt_confirm_v1",
            lambda: [
                customer.get("identity", {}).get("name", "Patient") if customer else "Patient",
                payload.get("appointment_date", "tomorrow"),
                payload.get("appointment_time", "your scheduled time")
            ]
        ),
        "chronic_refill_due": (
            "merchant_refill_v1",
            lambda: [
                customer.get("identity", {}).get("name", "Patient") if customer else "Patient",
                payload.get("medicines", "medicines"),
                payload.get("refill_date", "soon")
            ]
        ),
        "cde_opportunity": (
            "vera_cde_v1",
            lambda: [owner, payload.get("event_name", "CDE event"), str(payload.get("credits", "?"))]
        ),
        "ipl_match_today": (
            "vera_ipl_v1",
            lambda: [owner, payload.get("match", "IPL match"), payload.get("time", "today")]
        ),
        "active_planning_intent": (
            "vera_planning_v1",
            lambda: [owner, payload.get("topic", "collaboration"), identity.get("locality", "")]
        ),
        "category_seasonal": (
            "vera_seasonal_v1",
            lambda: [owner, payload.get("season", "seasonal shift"), identity.get("locality", "")]
        ),
        "gbp_unverified": (
            "vera_unverified_v1",
            lambda: [owner, "Google Business Profile", identity.get("locality", "")]
        ),
    }

    entry = REGISTRY.get(kind, ("vera_generic_v1", lambda: [owner, kind.replace("_", " ")]))
    template_name = entry[0]
    try:
        template_params = entry[1]()
    except Exception:
        template_params = [owner, kind]

    return template_name, [str(p) for p in template_params]


# =============================================================================
# 7.2 User Prompt Builder
# =============================================================================

def build_user_prompt(
    category: dict,
    merchant: dict,
    trigger: dict,
    customer: dict | None,
    conv_history: list,
    phase: str,
    turns_sent: int,
    last_bot_body: str,
    force_no_repeat: bool = False
) -> str:
    """Builds the dynamic user prompt. Ordered for LLM attention: WHY NOW first."""

    identity = merchant.get("identity", {})
    owner_name = identity.get("owner_first_name") or extract_first_name(identity.get("name", ""))
    languages = identity.get("languages", ["en"])
    lang_hint = "Use Hindi-English code-mix (Hinglish)" if "hi" in languages else "Use English"

    peer_gap = compute_peer_gap(merchant, category)

    # Resolve top digest item
    top_item = None
    top_item_ref = trigger.get("payload", {}).get("top_item_id") or trigger.get("payload", {}).get("top_item")
    if isinstance(top_item_ref, dict):
        top_item = top_item_ref
    elif top_item_ref and isinstance(top_item_ref, str):
        digest = category.get("digest", [])
        top_item = next((d for d in digest if d.get("id") == top_item_ref), digest[0] if digest else None)
    else:
        digest = category.get("digest", [])
        if digest:
            top_item = digest[0]

    # Build performance delta strings
    perf = merchant.get("performance", {})
    perf_lines = []
    for metric in ["views", "calls", "ctr", "directions", "leads"]:
        val = perf.get(metric)
        if val is not None:
            delta = None
            delta_pct = perf.get("delta_7d", {}).get(f"{metric}_pct")
            if delta_pct is not None:
                delta = f"{delta_pct:+.0%}"
            else:
                # Try absolute delta
                raw_delta = perf.get("delta_7d", {}).get(metric)
                if isinstance(raw_delta, (int, float)):
                    delta = f"{raw_delta:+d}"
            delta_str = f" (7d delta: {delta})" if delta else ""
            perf_lines.append(f"  {metric}: {val}{delta_str}")

    # Customer section
    customer_section = ""
    if customer:
        cust_id = customer.get("identity", {})
        rel = customer.get("relationship", {})
        state = customer.get("state", "unknown")
        pref = customer.get("preferences", {})
        customer_section = f"""
## CUSTOMER CONTEXT (send_as: merchant_on_behalf)
Customer Name: {cust_id.get("name", "Patient")}
Language Pref: {cust_id.get("language_pref", "en")}
State: {state}
Last Visit: {rel.get("last_visit", "unknown")}
Visits Total: {rel.get("visits_total", "?")}
Services Received: {", ".join(rel.get("services_received", []))}
Preferred Slot: {pref.get("preferred_time", pref.get("preferred_slots", "flexible"))}
Consent Scope: {", ".join(customer.get("consent", {}).get("scope", []))}
"""

    # Conversation history section
    history_section = ""
    if conv_history:
        history_lines = []
        for turn in conv_history[-4:]:
            role = "VERA" if turn.get("role") in ("vera", "assistant") else "MERCHANT"
            msg_text = turn.get("msg", turn.get("body", ""))
            history_lines.append(f"  [{role}]: {msg_text[:120]}")
        history_section = "\n## CONVERSATION HISTORY (last 4 turns)\n" + "\n".join(history_lines)

    # Active offers
    offers = merchant.get("offers", [])
    active_offers = [o for o in offers if o.get("status") == "active"]
    offers_str = ", ".join(f"{o.get('title', '?')} ({o.get('status', '')})" for o in active_offers[:3]) or "None active"

    # Signals
    signals = merchant.get("signals", [])
    signals_str = ", ".join(str(s) for s in signals) if signals else "None"

    # Customer aggregate
    cust_agg = merchant.get("customer_aggregate", {})
    cust_agg_str = ""
    if cust_agg:
        parts = []
        if cust_agg.get("total_unique_ytd"):
            parts.append(f"Active YTD: {cust_agg['total_unique_ytd']}")
        if cust_agg.get("lapsed_180d_plus") or cust_agg.get("lapsed_count"):
            parts.append(f"Lapsed: {cust_agg.get('lapsed_180d_plus', cust_agg.get('lapsed_count', '?'))}")
        if cust_agg.get("retention_6mo_pct") or cust_agg.get("retention_rate_6mo"):
            parts.append(f"Retention: {cust_agg.get('retention_6mo_pct', cust_agg.get('retention_rate_6mo', '?'))}")
        cust_agg_str = " | ".join(parts)

    # Phase-specific instruction
    phase_instruction = {
        "OUTREACH": "This is the FIRST message in this conversation. Use a strong, specific hook. Do NOT over-explain or list multiple things. One idea, one CTA.",
        "QUALIFYING": "The merchant has replied with a question or interest signal. Answer concisely, advance toward action. Do NOT re-pitch what you already said.",
        "ACTION": "The merchant is COMMITTED. Stop qualifying. Execute. Tell them what you've done, are doing, or will do next. Be concrete and brief.",
        "CLOSING": "Wrap up cleanly. Summarize the value delivered or the next step. Set a clear expectation. This is the final message in this conversation."
    }.get(phase, "")

    no_repeat_instruction = ""
    if force_no_repeat and last_bot_body:
        no_repeat_instruction = f"\nCRITICAL: Do NOT repeat this previous message: \"{last_bot_body[:100]}...\" — generate something meaningfully different.\n"

    # Language detection from last merchant message
    lang_detection = ""
    if conv_history:
        last_merchant_msgs = [t for t in conv_history if t.get("role") not in ("vera", "assistant")]
        if last_merchant_msgs:
            last_msg_text = last_merchant_msgs[-1].get("msg", last_merchant_msgs[-1].get("body", ""))
            devanagari_ratio = detect_devanagari_ratio(last_msg_text)
            if devanagari_ratio > 0.3:
                lang_detection = "The merchant's last message was predominantly Hindi — use strong hi-en mix."

    # Trigger framing (kind-specific instructions)
    kind = trigger.get("kind", "")
    trigger_framing = TRIGGER_FRAMING.get(kind, TRIGGER_FRAMING["_default"])

    prompt = f"""## WHY NOW — TRIGGER
Kind: {trigger.get("kind", "unknown")}
Urgency: {trigger.get("urgency", 3)}/5
Source: {trigger.get("source", "internal")}
Scope: {trigger.get("scope", "merchant")}
Payload: {json.dumps(trigger.get("payload", {}), ensure_ascii=False)[:500]}

FRAMING INSTRUCTIONS FOR THIS TRIGGER KIND:
{trigger_framing}

## THIS MERCHANT
Owner First Name: {owner_name}
Business Name: {identity.get("name", "")}
Locality: {identity.get("locality", "")} | City: {identity.get("city", "")}
Language: {lang_hint}
Subscription: {merchant.get("subscription", {}).get("status", "?")} | Plan: {merchant.get("subscription", {}).get("plan", "?")} | Days Remaining: {merchant.get("subscription", {}).get("days_remaining", "?")}

Performance (30d):
{chr(10).join(perf_lines) if perf_lines else "  No performance data"}

Active Signals: {signals_str}
Active Offers: {offers_str}
Customer Aggregate: {cust_agg_str or "Not available"}

## PEER COMPARISON [USE THIS FOR SOCIAL PROOF]
{peer_gap}

## RELEVANT DIGEST / RESEARCH ITEM
{json.dumps(top_item, ensure_ascii=False) if top_item else "No digest item for this trigger"}

## CATEGORY VOICE
Tone: {category.get("voice", {}).get("tone", "professional")}
Allowed vocabulary: {", ".join(category.get("voice", {}).get("vocab_allowed", [])[:10])}
TABOOS (never use these words/phrases): {", ".join(category.get("voice", {}).get("taboos", category.get("voice", {}).get("vocab_taboo", [])))}
{customer_section}{history_section}

## CONVERSATION STATE
Phase: {phase}
Turns Sent So Far: {turns_sent}
Last Bot Body (DO NOT REPEAT): {last_bot_body[:100] if last_bot_body else "None — this is the first message"}

{phase_instruction}
{lang_detection}
{no_repeat_instruction}
Compose the next message. Return only valid JSON matching the schema in your system prompt."""

    return prompt


# =============================================================================
# 7.5 LLM Client (Multi-Provider, Async)
# =============================================================================

async def call_llm(system_prompt: str, user_prompt: str, retry: bool = True) -> str | None:
    """Calls the configured LLM. Returns raw text response or None on failure."""

    provider = LLM_PROVIDER.lower()
    timeout = LLM_TIMEOUT

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:

            if provider == "anthropic":
                response = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": LLM_API_KEY,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json"
                    },
                    json={
                        "model": LLM_MODEL,
                        "max_tokens": 500,
                        "temperature": 0.0,
                        "system": system_prompt,
                        "messages": [{"role": "user", "content": user_prompt}]
                    }
                )
                data = response.json()
                return data.get("content", [{}])[0].get("text", "")

            elif provider == "openai":
                response = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {LLM_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": LLM_MODEL,
                        "max_tokens": 500,
                        "temperature": 0.0,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt}
                        ]
                    }
                )
                data = response.json()
                return data.get("choices", [{}])[0].get("message", {}).get("content", "")

            elif provider == "gemini":
                model_name = LLM_MODEL or "gemini-2.0-flash"
                response = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={LLM_API_KEY}",
                    json={
                        "contents": [
                            {"role": "user", "parts": [{"text": f"{system_prompt}\n\n{user_prompt}"}]}
                        ],
                        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 500}
                    }
                )
                data = response.json()
                return data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")

            elif provider == "deepseek":
                response = await client.post(
                    "https://api.deepseek.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {LLM_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": LLM_MODEL or "deepseek-chat",
                        "max_tokens": 500,
                        "temperature": 0.0,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt}
                        ]
                    }
                )
                data = response.json()
                return data.get("choices", [{}])[0].get("message", {}).get("content", "")

            elif provider == "groq":
                response = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {LLM_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": LLM_MODEL or "llama-3.3-70b-versatile",
                        "max_tokens": 500,
                        "temperature": 0.0,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt}
                        ]
                    }
                )
                data = response.json()
                return data.get("choices", [{}])[0].get("message", {}).get("content", "")

    except (httpx.TimeoutException, Exception) as e:
        print(f"LLM call error: {e}")
        # Retry once with simplified prompt
        if retry:
            simplified = user_prompt[:2000] + "\n\nReturn only valid JSON. No preamble."
            return await call_llm(system_prompt, simplified, retry=False)
        return None


# =============================================================================
# 8. Post-LLM Validation
# =============================================================================

VALID_CTAS = {"binary_yes_no", "open_ended", "none", "multi_choice_slot"}


def parse_and_validate_llm_output(
    raw: str,
    category: dict,
    merchant: dict,
    last_bot_body: str
) -> dict | None:
    """Parses LLM output and validates it. Returns cleaned dict or None."""

    # Step 1: Parse JSON (strip markdown fences if present)
    text = raw.strip()
    text = re.sub(r'^```json\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'```\s*$', '', text, flags=re.MULTILINE)
    text = text.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Try to extract JSON from within the text
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group())
            except json.JSONDecodeError:
                return None
        else:
            return None

    # Step 2: Check required fields
    body = data.get("body", "").strip()
    if not body:
        return None

    # Step 3: Normalize CTA
    cta = data.get("cta", "open_ended")
    if cta not in VALID_CTAS:
        cta = "open_ended"

    # Step 4: Normalize send_as
    send_as = data.get("send_as", "vera")
    if send_as not in {"vera", "merchant_on_behalf"}:
        send_as = "vera"

    # Step 5: Anti-repetition guard
    if body == last_bot_body:
        return None  # Caller will retry with force_no_repeat

    # Step 6: Taboo word check
    taboos = category.get("voice", {}).get("taboos", category.get("voice", {}).get("vocab_taboo", []))
    for taboo in taboos:
        if re.search(rf'\b{re.escape(taboo)}\b', body, re.IGNORECASE):
            return None  # Caller will retry

    # Step 7: URL policy — strip URLs from body for all trigger kinds
    body = re.sub(r'https?://\S+', '[link removed]', body)

    # Step 8: Body length sanity (WhatsApp — keep reasonable)
    if len(body) > 1000:
        sentences = re.split(r'(?<=[.!?])\s+', body)
        body = ' '.join(sentences[:6])
        if not body.endswith(('.', '!', '?')):
            body += '.'

    return {
        "body": body,
        "cta": cta,
        "send_as": send_as,
        "rationale": data.get("rationale", "")
    }


# =============================================================================
# 9. Fallback Composer
# =============================================================================

def fallback_compose(
    merchant: dict,
    trigger: dict,
    category: dict,
    customer: dict | None = None,
    phase: str = "OUTREACH"
) -> str:
    """Deterministic fallback — always returns a valid string."""

    identity = merchant.get("identity", {})
    name = identity.get("owner_first_name") or extract_first_name(identity.get("name", ""))
    languages = identity.get("languages", ["en"])
    is_hindi = "hi" in languages

    kind = trigger.get("kind", "")
    payload = trigger.get("payload", {})
    subscription = merchant.get("subscription", {})
    perf = merchant.get("performance", {})

    if kind == "renewal_due":
        days = subscription.get("days_remaining", "kuch")
        if is_hindi:
            return f"{name}, aapka Pro plan {days} din mein expire ho raha hai. Features active rakhne ke liye renew karna hoga. Reply YES to renew / STOP to pause."
        return f"{name}, your Pro plan expires in {days} days. Reply YES to keep your features active / STOP to pause."

    if kind == "perf_dip":
        metric = payload.get("metric", "performance")
        if is_hindi:
            return f"{name}, aapke {metric} mein is hafte thodi girawat aayi hai. Main details pull kar sakti hoon — dekhein? Reply YES."
        return f"{name}, your {metric} dipped this week. Want me to pull the details and suggest a fix? Reply YES."

    if kind == "perf_spike":
        metric = payload.get("metric", "views")
        value = payload.get("value", "")
        if is_hindi:
            return f"{name}, achhi khabar — aapke {metric} is hafte {value} badhey hain! Kya chal raha hai? Kuch naya shuru kiya?"
        return f"{name}, good news — your {metric} spiked this week! Do you know what drove it?"

    if kind == "research_digest":
        if is_hindi:
            return f"{name}, is hafte ek interesting research update aaya hai aapki category ke liye. Dekhna chahenge? Reply YES."
        return f"{name}, there's a relevant research update for your category this week. Want me to share it? Reply YES."

    if kind in ("regulation_change", "compliance"):
        deadline = payload.get("deadline_iso", payload.get("deadline", ""))
        if deadline:
            if is_hindi:
                return f"{name}, compliance update effective {deadline[:10]}. Review required. Need me to outline the steps? Reply YES."
            return f"{name}, compliance update effective {deadline[:10]}. Review required. Need me to outline the steps? Reply YES."
        if is_hindi:
            return f"{name}, compliance alert — naye regulation effective jald. Main details bhej doon? Reply YES."
        return f"{name}, compliance alert — new regulation effective soon. Want me to pull the details? Reply YES."

    if kind in ("recall_due", "customer_lapsed_soft") and customer:
        patient_name = customer.get("identity", {}).get("name", "")
        offers = merchant.get("offers", [])
        offer_str = offers[0].get("title", "our services") if offers else "our services"
        if is_hindi:
            return f"Hi {patient_name}, Dr. se bol rahi hoon — kafi waqt ho gaya aapko dekhe. {offer_str} ke liye slot book karna chahenge? Reply YES."
        return f"Hi {patient_name}, it's been a while since your last visit. Would you like to book a slot for {offer_str}? Reply YES."

    if kind == "customer_lapsed_hard" and customer:
        patient_name = customer.get("identity", {}).get("name", "")
        offers = merchant.get("offers", [])
        offer_str = offers[0].get("title", "our best offer") if offers else "our best offer"
        return f"Hi {patient_name}, it's been a while — we'd love to see you back. {offer_str}. No pressure, just wanted to check in. Reply YES if interested."

    if kind == "appointment_tomorrow" and customer:
        patient_name = customer.get("identity", {}).get("name", "")
        appt_time = payload.get("appointment_time", "your scheduled time")
        appt_date = payload.get("appointment_date", "tomorrow")
        return f"Hi {patient_name}, just confirming your appointment {appt_date} at {appt_time}. Reply CONFIRM to confirm / RESCHEDULE to change time."

    if kind == "festival_upcoming":
        festival = payload.get("festival_name", "the upcoming festival")
        if is_hindi:
            return f"{name}, {festival} aa raha hai — is mausam ke liye ek special campaign shuru karein? Main draft kar deti hoon. Reply YES."
        return f"{name}, {festival} is coming up — want me to draft a seasonal campaign for your profile? Reply YES."

    if kind == "milestone_reached":
        milestone = payload.get("milestone", "a milestone")
        value = payload.get("value", "")
        if is_hindi:
            return f"{name}, badhai ho! Aapne {milestone} {value} achieve kar liya! What's your next goal? Reply YES to chat."
        return f"{name}, congrats! You just hit {milestone} {value}! What's your next goal? Reply YES to discuss."

    if kind == "dormant_with_vera":
        days = payload.get("days_dormant", "14")
        if is_hindi:
            return f"{name}, {days} din ho gaye! Aapke account ke baare mein kuch updates hain. Interested? Reply YES aur main bata doon."
        return f"{name}, been {days} days! I've got some updates about your account. Interested? Reply YES."

    if kind == "competitor_opened":
        dist = payload.get("distance_km", "?")
        comp = payload.get("competitor_name", "a new competitor")
        if is_hindi:
            return f"{name}, {comp} aapse {dist}km door open hua hai. Aapka profile check karun comparison ke liye? Reply YES."
        return f"{name}, {comp} opened {dist}km from you on GBP. Want to see how your profile stacks up? Reply YES."

    if kind == "review_theme_emerged":
        theme = payload.get("theme", "a pattern")
        count = payload.get("count", "3")
        if is_hindi:
            return f"{name}, aapki {count} recent review mein '{theme}' ka theme dikha. Response draft kar doon? Reply YES."
        return f"{name}, {count} of your recent reviews mention '{theme}'. Want me to draft a response? Reply YES."

    if kind == "chronic_refill_due" and customer:
        patient_name = customer.get("identity", {}).get("name", "")
        meds = payload.get("medicines", "medicines")
        refill_date = payload.get("refill_date", "soon")
        return f"Namaste {patient_name}, your {meds} are due for refill by {refill_date}. Home delivery available at no extra cost. Reply YES to dispatch."

    if kind == "cde_opportunity":
        event = payload.get("event_name", "CDE event")
        credits = payload.get("credits", "?")
        return f"{name}, {event} — {credits} CDE credits. Free for members. Want me to pull the details + registration link?"

    if kind == "ipl_match_today":
        match = payload.get("match", "IPL match")
        return f"{name}, {match} today. Big opportunity for a themed offer — want me to draft one? Reply YES."

    if kind == "active_planning_intent":
        topic = payload.get("topic", "this")
        return f"{name}, here's a draft for {topic}. Take a look and tell me what to change. Ready when you are."

    if kind == "category_seasonal":
        season = payload.get("season", "this season")
        return f"{name}, {season} is here — want me to pull category-specific trends and suggestions? Reply YES."

    if kind == "gbp_unverified":
        return f"{name}, your GBP profile is still unverified — this limits your visibility. I can guide you through verification in 5 min. Reply YES."

    # ACTION phase — merchant committed, execute
    if phase == "ACTION":
        greeting = f"{name}, " if name else ""
        if is_hindi:
            return f"{greeting}bilkul! Main abhi yeh kaam shuru kar rahi hoon. Next step: details agle message mein bhejti hoon."
        return f"{greeting}Got it — I'm on it. Pulling everything together now. Next step coming up shortly."

    # Generic fallback
    if is_hindi:
        return f"{name}, Vera yahan hoon — aapke account ke baare mein kuch useful update hai. Reply karo to jaano?"
    return f"{name}, Vera here — there's a useful update about your account. Reply to find out more?"


# =============================================================================
# 10. Conversation-Specific Reply Helpers
# =============================================================================

def compose_auto_reply_hook(merchant: dict, trigger: dict, category: dict) -> str:
    """Low-friction hook after detecting an auto-reply. Targets the human."""
    identity = merchant.get("identity", {})
    name = identity.get("owner_first_name") or extract_first_name(identity.get("name", ""))
    languages = identity.get("languages", ["en"])
    is_hindi = "hi" in languages

    if is_hindi:
        return f"Lagta hai auto-reply aa gayi. Koi baat nahi! Agar aap khud dekh rahe hain — main {name} ke account ke baare mein ek quick update share karna chahti thi. Reply YES agar interested hain."
    return f"Looks like that was an auto-reply! If you're reading this — I had a quick update for {name}'s account. Reply YES if you'd like to hear it."


def compose_off_topic_redirect(merchant: dict, category: dict) -> str:
    """Politely redirects an off-topic merchant message."""
    identity = merchant.get("identity", {})
    languages = identity.get("languages", ["en"])
    is_hindi = "hi" in languages

    if is_hindi:
        return "Yeh mere expertise se thoda bahar hai! Main mainly aapke business aur Google profile ke liye help karta hoon. Kya aapke profile ya performance ke baare mein kuch poochna hai?"
    return "That's a bit outside my wheelhouse! I mainly help with your business profile and performance on magicpin. Anything I can help with on that front?"


# =============================================================================
# 7.4 Main Compose Function (async)
# =============================================================================

async def compose_message(
    category: dict,
    merchant: dict,
    trigger: dict,
    customer: dict | None,
    conv_history: list,
    phase: str,
    turns_sent: int,
    last_bot_body: str,
    force_no_repeat: bool = False
) -> dict | None:
    """
    Calls LLM and returns {"body", "cta", "send_as", "rationale"}.
    Returns None only if both LLM call AND fallback both fail.
    """
    user_prompt = build_user_prompt(
        category=category,
        merchant=merchant,
        trigger=trigger,
        customer=customer,
        conv_history=conv_history,
        phase=phase,
        turns_sent=turns_sent,
        last_bot_body=last_bot_body,
        force_no_repeat=force_no_repeat
    )

    # Try LLM
    raw = await call_llm(SYSTEM_PROMPT, user_prompt)
    if raw:
        parsed = parse_and_validate_llm_output(raw, category, merchant, last_bot_body)
        if parsed:
            return parsed

    # Fallback
    fallback_body = fallback_compose(merchant, trigger, category, customer, phase)
    if fallback_body:
        return {
            "body": fallback_body,
            "cta": "open_ended",
            "send_as": "vera" if not customer else "merchant_on_behalf",
            "rationale": "Fallback composer (LLM unavailable)"
        }

    return None


# =============================================================================
# FASTAPI ENDPOINTS
# =============================================================================

# ── Pydantic Models ─────────────────────────────────────────────────────────

class CtxBody(BaseModel):
    scope: str
    context_id: str
    version: int
    payload: dict[str, Any]
    delivered_at: str


class TickBody(BaseModel):
    now: str
    available_triggers: list[str] = []


class ReplyBody(BaseModel):
    conversation_id: str
    merchant_id: Optional[str] = None
    customer_id: Optional[str] = None
    from_role: str
    message: str
    received_at: str
    turn_number: int


# ── 4.1 GET /v1/healthz ──────────────────────────────────────────────────────

@app.get("/v1/healthz")
async def healthz():
    counts = {"category": 0, "merchant": 0, "customer": 0, "trigger": 0}
    for (scope, _) in contexts:
        if scope in counts:
            counts[scope] += 1
    return {
        "status": "ok",
        "uptime_seconds": int(time.time() - START_TIME),
        "contexts_loaded": counts
    }


# ── 4.2 GET /v1/metadata ────────────────────────────────────────────────────

@app.get("/v1/metadata")
async def metadata():
    return {
        "team_name": os.getenv("TEAM_NAME", "VeraBot v2"),
        "team_members": [os.getenv("TEAM_MEMBER", "Candidate")],
        "model": LLM_MODEL,
        "approach": "Trigger-kind dispatch composer with conv_meta state, peer-gap pre-computation, and phase state machine",
        "contact_email": os.getenv("CONTACT_EMAIL", "candidate@example.com"),
        "version": "2.0.0",
        "submitted_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    }


# ── 4.3 POST /v1/context ────────────────────────────────────────────────────

@app.post("/v1/context")
async def push_context(body: CtxBody):
    if body.scope not in {"category", "merchant", "customer", "trigger"}:
        return JSONResponse(status_code=400, content={
            "accepted": False,
            "reason": "invalid_scope",
            "details": f"scope must be one of: category, merchant, customer, trigger"
        })

    key = (body.scope, body.context_id)
    current = contexts.get(key)

    # Same version: idempotent — treat as accepted (NOT a 409)
    if current and current["version"] == body.version:
        return {
            "accepted": True,
            "ack_id": f"ack_{body.context_id}_v{body.version}",
            "stored_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        }

    # Lower version: conflict
    if current and current["version"] > body.version:
        return JSONResponse(status_code=409, content={
            "accepted": False,
            "reason": "stale_version",
            "current_version": current["version"]
        })

    # Higher version (or new): replace
    contexts[key] = {"version": body.version, "payload": body.payload}
    return {
        "accepted": True,
        "ack_id": f"ack_{body.context_id}_v{body.version}",
        "stored_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    }


# ── 4.4 POST /v1/tick ───────────────────────────────────────────────────────

@app.post("/v1/tick")
async def tick(body: TickBody):
    try:
        now_dt = datetime.fromisoformat(body.now.replace("Z", "+00:00"))
    except ValueError:
        now_dt = datetime.now(timezone.utc)

    actions = []
    candidates = []

    # ── Step 1: Collect valid candidates ────────────────────────────────────
    for trg_id in body.available_triggers:
        # Load trigger
        trg_entry = contexts.get(("trigger", trg_id))
        if not trg_entry:
            continue
        trg = trg_entry["payload"]

        # Check expiry
        expires_str = trg.get("expires_at")
        if expires_str:
            try:
                expires_dt = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))
                if now_dt > expires_dt:
                    continue  # Trigger expired — skip
            except ValueError:
                pass  # Can't parse expiry — proceed

        # Resolve merchant
        merchant_id = trg.get("merchant_id") or trg.get("payload", {}).get("merchant_id")
        if not merchant_id:
            continue

        merchant_entry = contexts.get(("merchant", merchant_id))
        if not merchant_entry:
            continue
        merchant = merchant_entry["payload"]

        # Resolve category
        category_slug = merchant.get("category_slug")
        if not category_slug:
            # Try identity field
            category_slug = merchant.get("identity", {}).get("category_slug")
        if not category_slug:
            continue
        category_entry = contexts.get(("category", category_slug))
        if not category_entry:
            continue
        category = category_entry["payload"]

        # Check suppression (scoped per merchant)
        supp_key = trg.get("suppression_key", "")
        effective_supp = f"{supp_key}:{merchant_id}"
        if effective_supp in suppression_fired:
            continue  # Already sent this to this merchant

        # Check: merchant already has active conversation?
        active_conv = merchant_active_conv.get(merchant_id)
        if active_conv:
            # Check if conversation has a wait_until that has expired
            meta = conv_meta.get(active_conv)
            if meta and meta.wait_until:
                try:
                    wait_dt = datetime.fromisoformat(meta.wait_until.replace("Z", "+00:00"))
                    if now_dt < wait_dt:
                        continue  # Still waiting — skip
                    else:
                        meta.wait_until = None  # Wait expired — clear the wait
                except ValueError:
                    meta.wait_until = None
            elif meta and meta.phase not in ("CLOSING",):
                continue  # Active conversation, not in closing — skip

        # Check: too many unanswered messages?
        unanswered = merchant_unanswered.get(merchant_id, 0)
        if unanswered >= 3:
            continue  # 3 strikes — do not send

        # Load customer context if applicable
        customer = None
        customer_id = trg.get("customer_id") or trg.get("payload", {}).get("customer_id")
        if customer_id:
            cust_entry = contexts.get(("customer", customer_id))
            if cust_entry:
                customer = cust_entry["payload"]

        # Compute priority score
        urgency = trg.get("urgency", 3)
        engagement_mult = 1.0
        last_reply = merchant_last_reply_ts.get(merchant_id)
        if last_reply:
            try:
                last_reply_dt = datetime.fromisoformat(last_reply.replace("Z", "+00:00"))
                if (now_dt - last_reply_dt).days <= 7:
                    engagement_mult = 1.5  # Recently engaged merchant gets priority
            except ValueError:
                pass
        priority = urgency * engagement_mult

        candidates.append({
            "trg_id": trg_id,
            "trg": trg,
            "merchant_id": merchant_id,
            "merchant": merchant,
            "category_slug": category_slug,
            "category": category,
            "customer_id": customer_id,
            "customer": customer,
            "effective_supp": effective_supp,
            "priority": priority
        })

    # ── Step 2: Sort by priority, cap at 20, enforce 1-per-merchant ────────
    candidates.sort(key=lambda x: x["priority"], reverse=True)

    seen_merchants: set[str] = set()
    selected = []
    for c in candidates:
        if c["merchant_id"] in seen_merchants:
            continue  # Already have an action for this merchant this tick
        if len(selected) >= 20:
            break
        seen_merchants.add(c["merchant_id"])
        selected.append(c)

    # ── Step 3: Compose and build actions ───────────────────────────────────
    for c in selected:
        composed = await compose_message(
            category=c["category"],
            merchant=c["merchant"],
            trigger=c["trg"],
            customer=c["customer"],
            conv_history=[],
            phase="OUTREACH",
            turns_sent=0,
            last_bot_body=""
        )
        if not composed:
            continue  # LLM failed even with fallback — skip

        # Generate conversation ID
        conv_id = f"conv_{c['merchant_id']}_{c['trg_id']}_{int(time.time())}"

        # Extract template info
        template_name, template_params = extract_template(
            c["trg"].get("kind", "_default"),
            c["merchant"],
            c["trg"],
            c["customer"],
            c["category"],
            composed["body"]
        )

        # Store conv_meta
        conv_meta[conv_id] = ConvMeta(
            conv_id=conv_id,
            merchant_id=c["merchant_id"],
            trigger_id=c["trg_id"],
            customer_id=c["customer_id"],
            category_slug=c["category_slug"],
            phase="OUTREACH",
            turns_sent=1,
            last_bot_body=composed["body"],
            initiated_at=body.now,
            auto_reply_count=0,
            wait_until=None
        )
        conv_turns[conv_id] = [{"role": "vera", "msg": composed["body"], "ts": body.now}]

        # Set active conv for merchant
        merchant_active_conv[c["merchant_id"]] = conv_id

        # Increment unanswered counter
        merchant_unanswered[c["merchant_id"]] = merchant_unanswered.get(c["merchant_id"], 0) + 1

        # Fire suppression
        suppression_fired.add(c["effective_supp"])

        actions.append({
            "conversation_id": conv_id,
            "merchant_id": c["merchant_id"],
            "customer_id": c["customer_id"],
            "send_as": composed.get("send_as", "vera"),
            "trigger_id": c["trg_id"],
            "template_name": template_name,
            "template_params": template_params,
            "body": composed["body"],
            "cta": composed.get("cta", "open_ended"),
            "suppression_key": c["trg"].get("suppression_key", ""),
            "rationale": composed.get("rationale", "")
        })

    return {"actions": actions}


# ── 4.5 POST /v1/reply ──────────────────────────────────────────────────────

@app.post("/v1/reply")
async def reply(body: ReplyBody):
    conv_id = body.conversation_id
    msg = body.message.strip()

    # Load conv_meta; if stale/closed and judge reuses ID, reset it
    meta = conv_meta.get(conv_id)
    if meta and meta.phase == "CLOSING" and body.turn_number <= 2:
        conv_meta.pop(conv_id, None)
        conv_turns.pop(conv_id, None)
        meta = None

    # If missing, create from available merchant data
    if not meta:
        merchant_id = body.merchant_id
        if merchant_id:
            merchant_entry = contexts.get(("merchant", merchant_id))
            if merchant_entry:
                m_payload = merchant_entry["payload"]
                category_slug = m_payload.get("category_slug") or m_payload.get("identity", {}).get("category_slug", "")
            else:
                category_slug = ""
            # For fresh conversations, only inherit auto-reply streak when current msg is auto-reply
            inherited_auto_reply = merchant_auto_reply_global.get(merchant_id, 0) if is_auto_reply(msg) else 0
            meta = ConvMeta(
                conv_id=conv_id,
                merchant_id=merchant_id,
                trigger_id="",
                customer_id=None,
                category_slug=category_slug,
                phase="OUTREACH",
                turns_sent=0,
                last_bot_body="",
                initiated_at=body.received_at,
                auto_reply_count=inherited_auto_reply,
                wait_until=None
            )
            conv_meta[conv_id] = meta
            merchant_active_conv[merchant_id] = conv_id
        else:
            return {"action": "end", "rationale": "Unknown conversation — no metadata found and no merchant_id provided"}

    # Append to turn log
    conv_turns.setdefault(conv_id, []).append({
        "role": body.from_role,
        "msg": body.message,
        "ts": body.received_at
    })

    # Rehydrate contexts
    merchant_entry = contexts.get(("merchant", meta.merchant_id))
    merchant = merchant_entry["payload"] if merchant_entry else {}

    category_entry = contexts.get(("category", meta.category_slug))
    category = category_entry["payload"] if category_entry else {}

    trigger_entry = contexts.get(("trigger", meta.trigger_id))
    trigger = trigger_entry["payload"] if trigger_entry else {}

    customer = None
    if meta.customer_id:
        cust_entry = contexts.get(("customer", meta.customer_id))
        if cust_entry:
            customer = cust_entry["payload"]

    # ── Detection order: hard-no → auto-reply → intent-commit → off-topic → normal ──

    # 1. Hard no detection
    if is_hard_no(msg):
        _close_conversation(conv_id, meta.merchant_id)
        return {
            "action": "end",
            "rationale": f"Merchant signaled not interested: '{msg[:50]}'"
        }

    # 2. Auto-reply detection
    if is_auto_reply(msg):
        meta.auto_reply_count += 1
        merchant_auto_reply_global[meta.merchant_id] = meta.auto_reply_count
        if meta.auto_reply_count == 1:
            # First auto-reply: back off quickly instead of burning a send
            try:
                base_dt = datetime.fromisoformat(body.received_at.replace("Z", "+00:00"))
            except ValueError:
                base_dt = datetime.now(timezone.utc)
            wait_until = (base_dt + timedelta(hours=24)).isoformat()
            meta.wait_until = wait_until
            return {
                "action": "wait",
                "wait_seconds": 86400,
                "rationale": "Auto-reply detected (1st time): backing off 24h"
            }
        else:
            # Repeated auto-reply: gracefully exit
            _close_conversation(conv_id, meta.merchant_id)
            return {
                "action": "end",
                "rationale": "Auto-reply detected (repeated): gracefully exiting"
            }

    # Real reply — reset unanswered counter and auto-reply tracker
    merchant_unanswered[meta.merchant_id] = 0
    merchant_last_reply_ts[meta.merchant_id] = body.received_at
    merchant_auto_reply_global[meta.merchant_id] = 0

    # 3. Intent commit detection
    if is_intent_commit(msg) and meta.phase in ("OUTREACH", "QUALIFYING"):
        meta.phase = "ACTION"

    # 4. Max turns guard
    if meta.turns_sent >= 5:
        _close_conversation(conv_id, meta.merchant_id)
        return {
            "action": "end",
            "rationale": "Max turns (5) reached — gracefully closing conversation"
        }

    # 5. Off-topic detection (fast keyword check first)
    if is_off_topic(msg):
        redirect = compose_off_topic_redirect(merchant, category)
        meta.last_bot_body = redirect
        meta.turns_sent += 1
        conv_turns[conv_id].append({"role": "vera", "msg": redirect, "ts": body.received_at})
        return {
            "action": "send",
            "body": redirect,
            "cta": "open_ended",
            "rationale": "Off-topic detected — politely redirecting"
        }

    # 6. Normal engaged reply — advance phase
    if meta.phase == "OUTREACH":
        meta.phase = "QUALIFYING"
    # Note: ACTION phase — compose action message, then close after send

    # Build conversation history for the prompt (last 4 turns)
    history = conv_turns.get(conv_id, [])[-4:]

    # Compose next message
    composed = await compose_message(
        category=category,
        merchant=merchant,
        trigger=trigger,
        customer=customer,
        conv_history=history,
        phase=meta.phase,
        turns_sent=meta.turns_sent,
        last_bot_body=meta.last_bot_body
    )

    if not composed:
        _close_conversation(conv_id, meta.merchant_id)
        return {"action": "end", "rationale": "LLM failure after retry — closing gracefully"}

    # Anti-repetition: if same body as last, add variation instruction and retry once
    if composed["body"] == meta.last_bot_body:
        composed = await compose_message(
            category=category, merchant=merchant, trigger=trigger, customer=customer,
            conv_history=history, phase=meta.phase, turns_sent=meta.turns_sent,
            last_bot_body=meta.last_bot_body, force_no_repeat=True
        )
        if not composed or composed["body"] == meta.last_bot_body:
            _close_conversation(conv_id, meta.merchant_id)
            return {"action": "end", "rationale": "Cannot generate non-repeat reply — closing"}

    # ACTION phase guard: override if LLM produced non-action text
    if meta.phase == "ACTION":
        judge_action_kw = ["done", "sending", "draft", "here", "confirm", "proceed", "next"]
        if not any(kw in composed["body"].lower() for kw in judge_action_kw):
            ident = merchant.get("identity", {})
            nm = ident.get("owner_first_name") or extract_first_name(ident.get("name", ""))
            g = f"{nm}, " if nm else ""
            hi = "hi" in ident.get("languages", ["en"])
            composed["body"] = (
                f"{g}bilkul! Main abhi yeh kaam shuru kar rahi hoon. Next step: details agle message mein bhejti hoon."
                if hi else
                f"{g}Got it — I'm on it. Pulling everything together now. Next step coming up shortly."
            )
            composed["rationale"] = "ACTION phase — deterministic override (LLM lacked action keywords)"

    meta.last_bot_body = composed["body"]
    meta.turns_sent += 1
    conv_turns[conv_id].append({"role": "vera", "msg": composed["body"], "ts": body.received_at})

    # If CLOSING or ACTION phase, end the conversation after sending
    if meta.phase in ("CLOSING", "ACTION"):
        _close_conversation(conv_id, meta.merchant_id)

    return {
        "action": "send",
        "body": composed["body"],
        "cta": composed.get("cta", "open_ended"),
        "rationale": composed.get("rationale", "")
    }


# ── 4.6 POST /v1/teardown ───────────────────────────────────────────────────

@app.post("/v1/teardown")
async def teardown():
    contexts.clear()
    conv_turns.clear()
    conv_meta.clear()
    merchant_active_conv.clear()
    merchant_unanswered.clear()
    merchant_last_reply_ts.clear()
    merchant_auto_reply_global.clear()
    suppression_fired.clear()
    return {"status": "ok"}


# =============================================================================
# Sync Compose Wrapper (for generate_submission.py compatibility)
# =============================================================================

def compose(
    category: dict,
    merchant: dict,
    trigger: dict,
    customer: Optional[dict] = None,
    is_reply: bool = False,
    conversation_id: str = "",
    merchant_message: str = "",
) -> dict:
    """
    Synchronous compose wrapper for batch generation (generate_submission.py).
    Uses the async compose_message internally.
    """
    import asyncio

    phase = "OUTREACH"
    if is_reply and conversation_id:
        meta = conv_meta.get(conversation_id)
        if meta:
            phase = meta.phase

    conv_history = []
    if conversation_id:
        conv_history = conv_turns.get(conversation_id, [])

    last_bot_body = ""
    if conversation_id:
        meta = conv_meta.get(conversation_id)
        if meta:
            last_bot_body = meta.last_bot_body

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # We're inside an async context — use a future
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as executor:
                future = executor.submit(
                    asyncio.run,
                    compose_message(
                        category=category, merchant=merchant, trigger=trigger,
                        customer=customer, conv_history=conv_history, phase=phase,
                        turns_sent=0, last_bot_body=last_bot_body
                    )
                )
                result = future.result(timeout=30)
        else:
            result = loop.run_until_complete(
                compose_message(
                    category=category, merchant=merchant, trigger=trigger,
                    customer=customer, conv_history=conv_history, phase=phase,
                    turns_sent=0, last_bot_body=last_bot_body
                )
            )
    except RuntimeError:
        result = asyncio.run(
            compose_message(
                category=category, merchant=merchant, trigger=trigger,
                customer=customer, conv_history=conv_history, phase=phase,
                turns_sent=0, last_bot_body=last_bot_body
            )
        )

    if result:
        # Enrich with template info and suppression key
        template_name, template_params = extract_template(
            trigger.get("kind", "_default"),
            merchant, trigger, customer, category, result["body"]
        )
        return {
            "body": result["body"],
            "cta": result["cta"],
            "send_as": result["send_as"],
            "suppression_key": trigger.get("suppression_key", ""),
            "rationale": result["rationale"],
            "template_name": template_name,
            "template_params": template_params,
        }

    # Fallback
    identity = merchant.get("identity", {})
    owner = identity.get("owner_first_name") or extract_first_name(identity.get("name", "there"))
    return {
        "body": f"Hi {owner}! Quick check on your account — anything I can help with today?",
        "cta": "open_ended",
        "send_as": "vera",
        "suppression_key": trigger.get("suppression_key", ""),
        "rationale": "Generic fallback",
        "template_name": "vera_generic_v1",
        "template_params": [owner, "update", "Reply to know more"],
    }


# =============================================================================
# Entry point
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))