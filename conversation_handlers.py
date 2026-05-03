"""
conversation_handlers.py — Multi-turn conversation handling for Vera Bot v2.

Compatible with bot.py v2 (implementation-spec.md). Uses ConvMeta state machine
for phase tracking, auto-reply detection, intent transitions, and off-topic handling.

Used as a tiebreaker in the challenge (not required for baseline scoring).
"""

from __future__ import annotations

from enum import Enum
from typing import Optional


class ConversationPhase(Enum):
    """What phase the conversation is currently in (mirrors ConvMeta.phase)."""
    OUTREACH = "OUTREACH"
    QUALIFYING = "QUALIFYING"
    ACTION = "ACTION"
    CLOSING = "CLOSING"


class MerchantSentiment(Enum):
    """Detected sentiment from merchant replies."""
    ENGAGED = "engaged"
    NEUTRAL = "neutral"
    HESITANT = "hesitant"
    FRUSTRATED = "frustrated"
    AUTO_REPLY = "auto_reply"


def respond(state: dict, merchant_message: str) -> dict:
    """
    Given the conversation state dict and the merchant's latest message,
    produce the next reply.

    The state dict contains:
      - conv_id, merchant_id, customer_id, trigger_id
      - phase (str), turns_sent (int), last_bot_body (str)
      - auto_reply_count (int)
      - sentiment (str)

    Returns dict with: action, body?, cta?, rationale

    This is called as an alternative to the built-in /v1/reply handler
    when more sophisticated conversation management is needed.
    """
    from bot import is_auto_reply, is_hard_no, is_intent_commit, is_off_topic
    from bot import compose_auto_reply_hook, compose_off_topic_redirect
    from bot import extract_first_name

    msg = merchant_message.strip().lower()

    # ── Phase transitions ──────────────────────────────────────────────────

    # Intent commit → go to action mode
    if is_intent_commit(msg) and state.get("phase") in ("OUTREACH", "QUALIFYING"):
        state["phase"] = "ACTION"
        state["sentiment"] = MerchantSentiment.ENGAGED.value
        return {
            "action": "send",
            "body": "Done! Executing now. Aapke liye ready ho raha hai — 2 minute.",
            "cta": "open_ended",
            "rationale": "Intent transition: merchant committed — switched to ACTION phase",
        }

    # Hard no → close
    if is_hard_no(msg):
        state["phase"] = "CLOSING"
        state["sentiment"] = MerchantSentiment.FRUSTRATED.value
        return {
            "action": "end",
            "rationale": "Merchant signaled disinterest — closing conversation permanently",
        }

    # Auto-reply handling
    if is_auto_reply(msg):
        state["auto_reply_count"] = state.get("auto_reply_count", 0) + 1
        state["sentiment"] = MerchantSentiment.AUTO_REPLY.value

        count = state["auto_reply_count"]
        if count >= 3:
            state["phase"] = "CLOSING"
            return {
                "action": "end",
                "rationale": f"Auto-reply {count}x — no real engagement. Closing.",
            }
        elif count >= 2:
            return {
                "action": "wait",
                "wait_seconds": 86400,
                "rationale": f"Auto-reply {count}x — backing off 24h.",
            }
        else:
            # Compose auto-reply hook using the merchant identity in state
            name = state.get("owner_name", state.get("merchant_id", ""))
            is_hindi = state.get("is_hindi", False)
            if is_hindi:
                body = f"Lagta hai auto-reply aa gayi. Koi baat nahi! Agar aap khud dekh rahe hain — main {name} ke account ke baare mein ek quick update share karna chahti thi. Reply YES agar interested hain."
            else:
                body = f"Looks like that was an auto-reply! If you're reading this — I had a quick update for {name}'s account. Reply YES if you'd like to hear it."
            return {
                "action": "send",
                "body": body,
                "cta": "binary_yes_no",
                "rationale": "Auto-reply detected once — flagging and waiting for real reply.",
            }

    # Off-topic detection
    if is_off_topic(msg):
        redirect = compose_off_topic_redirect(
            {"identity": {"languages": state.get("languages", ["en"])}}, {}
        )
        return {
            "action": "send",
            "body": redirect,
            "cta": "open_ended",
            "rationale": "Off-topic detected — politely redirecting",
        }

    # ── Normal flow by phase ──────────────────────────────────────────────

    phase = state.get("phase", "OUTREACH")

    if phase == "OUTREACH":
        # First reply to our initial message — move to qualifying
        state["phase"] = "QUALIFYING"
        state["sentiment"] = MerchantSentiment.ENGAGED.value
        name = state.get("owner_name", "")
        return {
            "action": "send",
            "body": f"Got it, {name}. Let me pull the relevant details. One quick question — what's been your biggest marketing challenge in the last month?",
            "cta": "open_ended",
            "rationale": "First engagement — transition to QUALIFYING with ask-the-merchant lever",
        }

    if phase == "QUALIFYING":
        q_count = state.get("qualifying_questions_asked", 0) + 1
        state["qualifying_questions_asked"] = q_count
        if q_count >= 2:
            # Don't keep qualifying — offer concrete action
            state["phase"] = "ACTION"
            return {
                "action": "send",
                "body": "Based on what you've shared, here's my recommendation — want me to execute? Reply YES and I'll handle it in 5 min.",
                "cta": "binary_yes_no",
                "rationale": "Qualifying complete (2 questions) — offer concrete action",
            }
        else:
            return {
                "action": "send",
                "body": "Understood. One more thing — what's a good time for me to send you updates like this? Morning, afternoon, or evening?",
                "cta": "open_ended",
                "rationale": "Continuing qualification — establishing preferences",
            }

    if phase == "ACTION":
        state["phase"] = "CLOSING"
        return {
            "action": "send",
            "body": "Working on it. Should be done in a couple of minutes. Anything else while I'm at it?",
            "cta": "open_ended",
            "rationale": "Action in progress — keeping merchant engaged while executing",
        }

    if phase == "CLOSING":
        return {
            "action": "end",
            "rationale": "Conversation in CLOSING phase — ending gracefully.",
        }

    # Default: neutral continuation
    return {
        "action": "send",
        "body": "Got it. Let me take care of that for you.",
        "cta": "open_ended",
        "rationale": "Generic continuation — maintaining engagement",
    }