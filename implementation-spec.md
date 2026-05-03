# Vera Bot — Complete Implementation Specification

**Purpose**: This is the authoritative coding spec. Feed this entire document to an LLM to produce `bot.py`. Every data structure, every function, every prompt, every edge case is described here. No decisions are left to the coder.

---

## 0. Technology Stack

- **Framework**: FastAPI (Python 3.11+)
- **Dependencies**: `fastapi`, `uvicorn`, `httpx` (for async LLM calls), `python-dotenv`
- **No external database** — everything in-memory (dicts, sets)
- **Single file**: `bot.py` (all code lives here; optionally `conversation_handlers.py` as a separate module)
- **Run**: `uvicorn bot:app --host 0.0.0.0 --port 8080`

---

## 1. Environment Variables

```
LLM_PROVIDER=anthropic          # anthropic | openai | gemini | deepseek | groq
LLM_API_KEY=sk-...              # provider API key
LLM_MODEL=claude-sonnet-4-6     # exact model string
PORT=8080                       # optional, default 8080
```

---

## 2. Global In-Memory State

Define these module-level variables at the top of `bot.py`. All are dict/set; no ORM, no SQLite.

```python
import time
from dataclasses import dataclass, field
from typing import Optional

START_TIME = time.time()

# ── Context store ──────────────────────────────────────────────────────────────
# Key: (scope: str, context_id: str)
# Value: {"version": int, "payload": dict}
contexts: dict[tuple[str, str], dict] = {}

# ── Conversation stores ────────────────────────────────────────────────────────
# conv_turns: raw turn log per conversation
# Key: conv_id, Value: list of {"role": str, "msg": str, "ts": str}
conv_turns: dict[str, list] = {}

# conv_meta: structured metadata per conversation (see §3)
# Key: conv_id, Value: ConvMeta
conv_meta: dict[str, "ConvMeta"] = {}

# ── Per-merchant tracking ──────────────────────────────────────────────────────
# merchant_active_conv: which conversation is currently open for this merchant
# Key: merchant_id, Value: conv_id | None
merchant_active_conv: dict[str, Optional[str]] = {}

# merchant_unanswered: consecutive sends with no real reply
# Key: merchant_id, Value: int count
merchant_unanswered: dict[str, int] = {}

# merchant_last_reply_ts: ISO timestamp of last real merchant reply
# Key: merchant_id, Value: str ISO timestamp
merchant_last_reply_ts: dict[str, str] = {}

# ── Suppression ────────────────────────────────────────────────────────────────
# Format: "{suppression_key}:{merchant_id}" — scoped per merchant
suppression_fired: set[str] = set()
```

---

## 3. ConvMeta Dataclass

This is the critical piece missing from the original plan. Every conversation started by the bot must have a ConvMeta entry. The `/v1/reply` handler reads it to reconstruct full context.

```python
@dataclass
class ConvMeta:
    conv_id: str
    merchant_id: str
    trigger_id: str
    customer_id: Optional[str]
    category_slug: str          # Cached so /v1/reply can look up category without re-deriving
    phase: str                  # OUTREACH | QUALIFYING | ACTION | CLOSING
    turns_sent: int             # Number of bot messages sent in this conversation
    last_bot_body: str          # For anti-repetition guard
    initiated_at: str           # ISO timestamp
    auto_reply_count: int       # Consecutive auto-replies seen
    wait_until: Optional[str]   # ISO timestamp; if set, skip in tick until this time passes
```

**Rules**:
- Created in `/v1/tick` before returning each action.
- Updated in `/v1/reply` after processing each turn.
- Never deleted until `/v1/teardown` or `action: end` is returned.

---

## 4. Endpoints — Complete Specification

### 4.1 `GET /v1/healthz`

```python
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
```

### 4.2 `GET /v1/metadata`

```python
@app.get("/v1/metadata")
async def metadata():
    return {
        "team_name": "YourTeamName",
        "team_members": ["YourName"],
        "model": os.getenv("LLM_MODEL", "claude-sonnet-4-6"),
        "approach": "Trigger-kind dispatch composer with conv_meta state, peer-gap pre-computation, and phase state machine",
        "contact_email": "your@email.com",
        "version": "2.0.0",
        "submitted_at": "2026-05-03T00:00:00Z"
    }
```

### 4.3 `POST /v1/context`

```python
class CtxBody(BaseModel):
    scope: str
    context_id: str
    version: int
    payload: dict[str, Any]
    delivered_at: str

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
            "stored_at": datetime.utcnow().isoformat() + "Z"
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
        "stored_at": datetime.utcnow().isoformat() + "Z"
    }
```

**Critical rule**: Same version → `200 accepted: true`. Lower version → `409`. Higher or new → `200 accepted: true` with replace.

### 4.4 `POST /v1/tick`

This is the most complex endpoint. Full logic:

```python
class TickBody(BaseModel):
    now: str
    available_triggers: list[str] = []

@app.post("/v1/tick")
async def tick(body: TickBody):
    now_dt = datetime.fromisoformat(body.now.replace("Z", "+00:00"))
    actions = []
    candidates = []
    
    # ── Step 1: Collect valid candidates ─────────────────────────────────────
    for trg_id in body.available_triggers:
        # Load trigger
        trg_entry = contexts.get(("trigger", trg_id))
        if not trg_entry:
            continue
        trg = trg_entry["payload"]
        
        # Check expiry
        expires_str = trg.get("expires_at")
        if expires_str:
            expires_dt = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))
            if now_dt > expires_dt:
                continue  # Trigger expired — skip
        
        # Resolve merchant
        merchant_id = trg.get("merchant_id") or trg.get("payload", {}).get("merchant_id")
        if not merchant_id:
            continue
        
        merchant_entry = contexts.get(("merchant", merchant_id))
        if not merchant_entry:
            continue
        merchant = merchant_entry["payload"]
        
        # Resolve category
        category_slug = merchant.get("category_slug") or merchant.get("identity", {}).get("category_slug")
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
                wait_dt = datetime.fromisoformat(meta.wait_until.replace("Z", "+00:00"))
                if now_dt < wait_dt:
                    continue  # Still waiting — skip
                else:
                    # Wait expired — clear the wait, allow new message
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
        last_reply = merchant_last_reply_ts.get(merchant_id)
        engagement_mult = 1.0
        if last_reply:
            last_reply_dt = datetime.fromisoformat(last_reply.replace("Z", "+00:00"))
            if (now_dt - last_reply_dt).days <= 7:
                engagement_mult = 1.5  # Recently engaged merchant gets priority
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
    
    # ── Step 2: Sort by priority, cap at 20, enforce 1-per-merchant ──────────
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
    
    # ── Step 3: Compose and build actions ─────────────────────────────────────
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
```

### 4.5 `POST /v1/reply`

```python
class ReplyBody(BaseModel):
    conversation_id: str
    merchant_id: Optional[str] = None
    customer_id: Optional[str] = None
    from_role: str
    message: str
    received_at: str
    turn_number: int

@app.post("/v1/reply")
async def reply(body: ReplyBody):
    conv_id = body.conversation_id
    
    # Load conv_meta — if missing, end
    meta = conv_meta.get(conv_id)
    if not meta:
        return {"action": "end", "rationale": "Unknown conversation — no metadata found"}
    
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
    
    msg = body.message.strip()
    
    # ── Detection order matters: hard-no → auto-reply → intent-commit → off-topic → normal ──
    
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
        if meta.auto_reply_count == 1:
            # First auto-reply: send a low-friction human hook
            hook = compose_auto_reply_hook(merchant, trigger, category)
            meta.last_bot_body = hook
            meta.turns_sent += 1
            return {
                "action": "send",
                "body": hook,
                "cta": "binary_yes_no",
                "rationale": "Auto-reply detected (1st time): sending low-friction human hook"
            }
        elif meta.auto_reply_count == 2:
            # Second auto-reply: wait 24 hours
            wait_until = (datetime.fromisoformat(body.received_at.replace("Z", "+00:00"))
                          + timedelta(hours=24)).isoformat() + "Z"
            meta.wait_until = wait_until
            return {
                "action": "wait",
                "wait_seconds": 86400,
                "rationale": "Auto-reply detected (2nd time): backing off 24h"
            }
        else:
            # Third auto-reply: gracefully exit
            _close_conversation(conv_id, meta.merchant_id)
            return {
                "action": "end",
                "rationale": "Auto-reply detected (3rd time): gracefully exiting"
            }
    
    # Real reply — reset unanswered counter
    merchant_unanswered[meta.merchant_id] = 0
    merchant_last_reply_ts[meta.merchant_id] = body.received_at
    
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
        return {
            "action": "send",
            "body": redirect,
            "cta": "open_ended",
            "rationale": "Off-topic detected — politely redirecting"
        }
    
    # 6. Normal engaged reply — advance phase
    if meta.phase == "OUTREACH":
        meta.phase = "QUALIFYING"
    elif meta.phase == "ACTION":
        meta.phase = "CLOSING"
    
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
    
    meta.last_bot_body = composed["body"]
    meta.turns_sent += 1
    conv_turns[conv_id].append({"role": "vera", "msg": composed["body"], "ts": body.received_at})
    
    # If CLOSING phase, end the conversation after sending
    if meta.phase == "CLOSING":
        _close_conversation(conv_id, meta.merchant_id)
    
    return {
        "action": "send",
        "body": composed["body"],
        "cta": composed.get("cta", "open_ended"),
        "rationale": composed.get("rationale", "")
    }
```

### 4.6 `POST /v1/teardown`

```python
@app.post("/v1/teardown")
async def teardown():
    contexts.clear()
    conv_turns.clear()
    conv_meta.clear()
    merchant_active_conv.clear()
    merchant_unanswered.clear()
    merchant_last_reply_ts.clear()
    suppression_fired.clear()
    return {"status": "ok"}
```

---

## 5. Helper Functions

### 5.1 `_close_conversation`

```python
def _close_conversation(conv_id: str, merchant_id: str):
    """Mark a conversation as done. Clear the active conv pointer for this merchant."""
    merchant_active_conv[merchant_id] = None
    if conv_id in conv_meta:
        conv_meta[conv_id].phase = "CLOSING"
```

### 5.2 `extract_first_name`

```python
def extract_first_name(full_name: str) -> str:
    """Strip honorifics and return first meaningful name token."""
    honorifics = ["Dr.", "MD.", "Mr.", "Mrs.", "Ms.", "Prof.", "CA.", "Adv.", "Er."]
    name = full_name.strip()
    for h in honorifics:
        name = name.replace(h, "").strip()
    parts = name.split()
    return parts[0] if parts else full_name
```

### 5.3 `compute_peer_gap`

```python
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
    if m_ctr and p_ctr:
        gap_pct = (m_ctr - p_ctr) / p_ctr
        direction = "ABOVE" if gap_pct > 0 else "BELOW"
        lines.append(f"CTR {m_ctr:.1%} vs peer {p_ctr:.1%} — {abs(gap_pct):.0%} {direction} peer median")
    
    # Rating gap
    m_rating = merchant.get("performance", {}).get("rating") or merchant.get("identity", {}).get("rating")
    p_rating = peer.get("avg_rating")
    if m_rating and p_rating:
        gap = m_rating - p_rating
        direction = "above" if gap > 0 else "below"
        lines.append(f"Rating {m_rating:.1f}★ vs peer avg {p_rating:.1f}★ ({abs(gap):.1f} {direction} peer)")
    
    # Reviews gap
    m_reviews = merchant.get("performance", {}).get("reviews_count")
    p_reviews = peer.get("avg_reviews")
    if m_reviews and p_reviews:
        gap_pct = (m_reviews - p_reviews) / p_reviews
        direction = "ABOVE" if gap_pct > 0 else "BELOW"
        lines.append(f"Reviews {m_reviews} vs peer avg {p_reviews:.0f} — {abs(gap_pct):.0%} {direction} peer avg")
    
    return " | ".join(lines) if lines else "Peer comparison data not available"
```

### 5.4 `is_auto_reply`

```python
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
]

import re

def is_auto_reply(msg: str) -> bool:
    for pattern in AUTO_REPLY_PATTERNS:
        if re.search(pattern, msg):
            return True
    return False
```

### 5.5 `is_hard_no`

```python
HARD_NO_PATTERNS = [
    r"(?i)\bno thanks?\b",
    r"(?i)\bnot interested\b",
    r"(?i)\bstop\b",
    r"(?i)\bunsubscribe\b",
    r"(?i)\bdo not (contact|message|disturb)\b",
    r"(?i)\bband karo\b",
    r"(?i)\bmat bhejo\b",
    r"(?i)\bpareshaan mat karo\b",
    r"(?i)\bblock kar\b",
    r"(?i)\bnahi chahiye\b",
    r"(?i)\bOPT.?OUT\b",
]

def is_hard_no(msg: str) -> bool:
    for pattern in HARD_NO_PATTERNS:
        if re.search(pattern, msg):
            return True
    return False
```

### 5.6 `is_intent_commit`

```python
INTENT_COMMIT_PHRASES = [
    # English
    "let's do it", "lets do it", "go ahead", "yes please", "I want to join",
    "sign me up", "sounds good", "I'm in", "i'm in", "let's proceed",
    "proceed", "start it", "do it", "okay yes", "ok yes", "yes go",
    # Hindi / Hinglish
    "haan", "kar do", "chalega", "theek hai", "bilkul", "zaroor",
    "shuru karo", "karo", "confirm", "done", "agree", "accepted",
    "han ji", "ha ji", "haan ji", "ha kar do", "karte hai", "krte h",
]

def is_intent_commit(msg: str) -> bool:
    msg_lower = msg.lower().strip()
    for phrase in INTENT_COMMIT_PHRASES:
        if phrase in msg_lower:
            return True
    return False
```

### 5.7 `is_off_topic`

```python
OFF_TOPIC_KEYWORDS = [
    "weather", "cricket", "politics", "movie", "film", "recipe", "news",
    "joke", "poem", "mausam", "khabar", "mera naam", "personal",
]

def is_off_topic(msg: str) -> bool:
    """Fast keyword check. For ambiguous cases, falls through to normal handling."""
    msg_lower = msg.lower()
    # Hard off-topic matches
    for kw in OFF_TOPIC_KEYWORDS:
        if kw in msg_lower and len(msg.split()) < 8:
            return True
    return False
```

### 5.8 `detect_language_ratio`

```python
def detect_devanagari_ratio(msg: str) -> float:
    """Returns fraction of characters that are Devanagari Unicode."""
    if not msg:
        return 0.0
    devanagari = sum(1 for c in msg if '\u0900' <= c <= '\u097F')
    return devanagari / len(msg)
```

---

## 6. Template Registry

Every first-touch message needs `template_name` and `template_params`. Computed deterministically — no LLM.

```python
def extract_template(
    kind: str,
    merchant: dict,
    trigger: dict,
    customer: dict | None,
    category: dict,
    body: str
) -> tuple[str, list[str]]:
    """Returns (template_name, template_params) for the given trigger kind."""
    
    owner = extract_first_name(merchant.get("identity", {}).get("name", ""))
    payload = trigger.get("payload", {})
    peer = compute_peer_gap(merchant, category)
    subscription = merchant.get("subscription", {})
    
    REGISTRY = {
        "research_digest": (
            "vera_research_digest_v1",
            lambda: [
                owner,
                payload.get("top_item", {}).get("source", "JIDA"),
                payload.get("top_item", {}).get("title", "")[:60]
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
        "perf_dip": (
            "vera_perf_concern_v1",
            lambda: [owner, payload.get("metric", "performance"), peer]
        ),
        "perf_spike": (
            "vera_milestone_v1",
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
            lambda: [owner, str(payload.get("distance_km", "?")) + "km", payload.get("competitor_name", "a new competitor")]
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
                "Wednesday 6pm or Thursday 5pm"  # Extract from payload if present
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
    }
    
    entry = REGISTRY.get(kind, ("vera_generic_v1", lambda: [owner, kind.replace("_", " ")]))
    template_name = entry[0]
    try:
        template_params = entry[1]()
    except Exception:
        template_params = [owner, kind]
    
    return template_name, [str(p) for p in template_params]
```

---

## 7. Composer — The Core

### 7.1 System Prompt (Static — Loaded Once)

This exact text goes into the system prompt. Do not summarize or alter it.

```python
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
- ❌ Generic offers ("Flat 30% off") when service+price is available ("Dental Cleaning @ ₹299")
- ❌ Multiple CTAs in one message
- ❌ CTA buried in the middle — it must be the LAST sentence
- ❌ Long preambles ("I hope this message finds you well. I wanted to reach out today to…")
- ❌ Re-introducing yourself after the first message ("Hi, I'm Vera from magicpin…")
- ❌ Promotional tone for clinical categories (dentists, pharmacies, doctors)
- ❌ Hallucinating data not in the contexts (fake competitor names, fake research, fake stats)
- ❌ Repeating the same body as the previous message in this conversation
- ❌ URLs in body for sales triggers — only allowed for research/compliance citations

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
```

### 7.2 User Prompt Builder

```python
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
    owner_name = extract_first_name(identity.get("name", ""))
    languages = identity.get("languages", ["en"])
    lang_hint = "Use Hindi-English code-mix (Hinglish)" if "hi" in languages else "Use English"
    
    peer_gap = compute_peer_gap(merchant, category)
    
    # Resolve top digest item
    top_item = None
    top_item_id = trigger.get("payload", {}).get("top_item_id") or trigger.get("payload", {}).get("top_item")
    if isinstance(top_item_id, dict):
        top_item = top_item_id
    elif top_item_id and isinstance(top_item_id, str):
        digest = category.get("digest", [])
        top_item = next((d for d in digest if d.get("id") == top_item_id), digest[0] if digest else None)
    else:
        digest = category.get("digest", [])
        if digest:
            top_item = digest[0]
    
    # Trigger framing (kind-specific instructions)
    kind = trigger.get("kind", "")
    trigger_framing = TRIGGER_FRAMING.get(kind, TRIGGER_FRAMING["_default"])
    
    # Build performance delta strings
    perf = merchant.get("performance", {})
    perf_lines = []
    for metric in ["views", "calls", "ctr", "directions", "leads"]:
        val = perf.get(f"{metric}_30d") or perf.get(metric)
        delta = perf.get(f"{metric}_delta_7d") or perf.get(f"{metric}_7d_delta")
        if val is not None:
            delta_str = f" (7d delta: {delta:+.0%})" if isinstance(delta, float) else (f" (7d delta: {delta:+d})" if isinstance(delta, int) else "")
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
Preferred Slot: {pref.get("preferred_time", "flexible")}
Consent Scope: {", ".join(customer.get("consent", {}).get("scope", []))}
"""
    
    # Conversation history section
    history_section = ""
    if conv_history:
        history_lines = []
        for turn in conv_history[-4:]:
            role = "VERA" if turn["role"] in ("vera", "assistant") else "MERCHANT"
            history_lines.append(f"  [{role}]: {turn['msg'][:120]}")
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
        cust_agg_str = f"Active: {cust_agg.get('active_count', '?')} | Lapsed: {cust_agg.get('lapsed_count', '?')} | Retention: {cust_agg.get('retention_rate_6mo', '?')}"
    
    # Phase-specific instruction
    phase_instruction = {
        "OUTREACH": "This is the FIRST message in this conversation. Use a strong, specific hook. Do NOT over-explain or list multiple things. One idea, one CTA.",
        "QUALIFYING": "The merchant has replied with a question or interest signal. Answer concisely, advance toward action. Do NOT re-pitch what you already said.",
        "ACTION": "The merchant is COMMITTED. Stop qualifying. Execute. Tell them what you've done, are doing, or will do next. Be concrete and brief.",
        "CLOSING": "Wrap up cleanly. Summarize the value delivered or the next step. Set a clear expectation. This is the final message in this conversation."
    }.get(phase, "")
    
    no_repeat_instruction = f"\nCRITICAL: Do NOT repeat this previous message: \"{last_bot_body[:100]}...\" — generate something meaningfully different.\n" if force_no_repeat else ""
    
    # Language detection from last merchant message
    lang_detection = ""
    if conv_history:
        last_merchant_msgs = [t for t in conv_history if t["role"] not in ("vera", "assistant")]
        if last_merchant_msgs:
            last_msg = last_merchant_msgs[-1]["msg"]
            devanagari_ratio = detect_devanagari_ratio(last_msg)
            if devanagari_ratio > 0.3:
                lang_detection = "The merchant's last message was predominantly Hindi — use strong hi-en mix."
    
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
TABOOS (never use these words/phrases): {", ".join(category.get("voice", {}).get("taboos", []))}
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
```

### 7.3 Trigger-Kind Framing Table

```python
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
    "_default": """
Lever: SPECIFICITY + RECIPROCITY
- Lead with the most specific piece of data available
- Frame as a useful heads-up from a colleague
- One concrete action item
- CTA: open_ended
"""
}
```

### 7.4 Main Compose Function

```python
import json
import httpx
import os
from datetime import datetime, timedelta

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "claude-sonnet-4-6")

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
    fallback_body = fallback_compose(merchant, trigger, category, customer)
    if fallback_body:
        return {
            "body": fallback_body,
            "cta": "open_ended",
            "send_as": "vera" if not customer else "merchant_on_behalf",
            "rationale": "Fallback composer (LLM unavailable)"
        }
    
    return None
```

### 7.5 LLM Client (Multi-Provider)

```python
async def call_llm(system_prompt: str, user_prompt: str, retry: bool = True) -> str | None:
    """Calls the configured LLM. Returns raw text response or None on failure."""
    
    provider = LLM_PROVIDER.lower()
    timeout = 25.0  # Leave 5s buffer for the 30s hard limit
    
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
    
    except httpx.TimeoutException:
        return None
    except Exception as e:
        print(f"LLM call error: {e}")
        # Retry once with simplified prompt
        if retry:
            simplified = user_prompt[:2000] + "\n\nReturn only valid JSON. No preamble."
            return await call_llm(system_prompt, simplified, retry=False)
        return None
```

---

## 8. Post-LLM Validation

```python
VALID_CTAS = {"binary_yes_no", "open_ended", "none", "multi_choice_slot"}
URL_PATTERN = re.compile(r'https?://\S+')
ALLOWED_URL_TRIGGERS = {"research_digest", "regulation_change", "compliance"}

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
            except:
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
    taboos = category.get("voice", {}).get("taboos", [])
    for taboo in taboos:
        if re.search(rf'\b{re.escape(taboo)}\b', body, re.IGNORECASE):
            return None  # Caller will retry
    
    # Step 7: URL policy
    # URLs are only allowed for research/compliance triggers
    # We don't have trigger context here, so just flag if body has URLs
    # The caller can handle this based on trigger kind
    # For now: don't strip — let it pass. The system prompt enforces the rule.
    
    # Step 8: Body length sanity (WhatsApp — keep reasonable)
    if len(body) > 1000:
        # Truncate at sentence boundary
        sentences = body.split('. ')
        truncated = '. '.join(sentences[:6]) + ('.' if not sentences[5].endswith('.') else '')
        body = truncated
    
    return {
        "body": body,
        "cta": cta,
        "send_as": send_as,
        "rationale": data.get("rationale", "")
    }
```

---

## 9. Fallback Composer

Used when LLM fails (timeout, invalid JSON, empty body after retry). Must NEVER return None for common trigger kinds.

```python
def fallback_compose(
    merchant: dict,
    trigger: dict,
    category: dict,
    customer: dict | None = None
) -> str:
    """Deterministic fallback — always returns a valid string."""
    
    identity = merchant.get("identity", {})
    name = extract_first_name(identity.get("name", ""))
    languages = identity.get("languages", ["en"])
    is_hindi = "hi" in languages
    
    kind = trigger.get("kind", "")
    payload = trigger.get("payload", {})
    subscription = merchant.get("subscription", {})
    
    if kind == "renewal_due":
        days = subscription.get("days_remaining", "kuch")
        if is_hindi:
            return f"{name}, aapka Pro plan {days} din mein expire ho raha hai. Features active rakhne ke liye renew karna hoga. Reply YES to renew."
        return f"{name}, your Pro plan expires in {days} days. Reply YES to keep your features active."
    
    if kind == "perf_dip":
        metric = payload.get("metric", "performance")
        if is_hindi:
            return f"{name}, aapke {metric} mein is hafte thodi girawat aayi hai. Main details pull kar sakti hoon — dekhein? Reply YES."
        return f"{name}, your {metric} dipped this week. Want me to pull the details and suggest a fix? Reply YES."
    
    if kind == "perf_spike":
        metric = payload.get("metric", "views")
        if is_hindi:
            return f"{name}, achhi khabar — aapke {metric} is hafte kaafi badhey hain! Kya chal raha hai? Kuch naya shuru kiya?"
        return f"{name}, good news — your {metric} spiked this week! Do you know what drove it?"
    
    if kind == "research_digest":
        if is_hindi:
            return f"{name}, is hafte ek interesting research update aaya hai aapki category ke liye. Dekhna chahenge? Reply YES."
        return f"{name}, there's a relevant research update for your category this week. Want me to share it? Reply YES."
    
    if kind in ("recall_due", "customer_lapsed_soft") and customer:
        patient_name = customer.get("identity", {}).get("name", "")
        offers = merchant.get("offers", [])
        offer_str = offers[0].get("title", "our services") if offers else "our services"
        if is_hindi:
            return f"Hi {patient_name}, Dr. se bol rahi hoon — kafi waqt ho gaya aapko dekhe. {offer_str} ke liye slot book karna chahenge? Reply YES."
        return f"Hi {patient_name}, it's been a while since your last visit. Would you like to book a slot for {offer_str}? Reply YES."
    
    if kind == "appointment_tomorrow" and customer:
        patient_name = customer.get("identity", {}).get("name", "")
        appt_time = payload.get("appointment_time", "your scheduled time")
        return f"Hi {patient_name}, just confirming your appointment tomorrow at {appt_time}. Reply CONFIRM to confirm."
    
    if kind == "festival_upcoming":
        festival = payload.get("festival_name", "the upcoming festival")
        if is_hindi:
            return f"{name}, {festival} aa raha hai — is mausam ke liye ek special campaign shuru karein? Main draft kar deti hoon. Reply YES."
        return f"{name}, {festival} is coming up — want me to draft a seasonal campaign for your profile? Reply YES."
    
    # Generic fallback
    if is_hindi:
        return f"{name}, Vera yahan hoon — aapke account ke baare mein kuch useful update hai. Reply karo to jaano?"
    return f"{name}, Vera here — there's a useful update about your account. Reply to find out more?"
```

---

## 10. Conversation-Specific Reply Helpers

```python
def compose_auto_reply_hook(merchant: dict, trigger: dict, category: dict) -> str:
    """Low-friction hook after detecting an auto-reply. Targets the human."""
    identity = merchant.get("identity", {})
    name = extract_first_name(identity.get("name", ""))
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
```

---

## 11. Complete imports and app setup

Put this at the top of `bot.py`:

```python
import os
import re
import json
import time
import asyncio
from datetime import datetime, timedelta
from typing import Optional, Any
from dataclasses import dataclass, field

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import httpx

app = FastAPI(title="Vera Bot")
START_TIME = time.time()

# All global state variables (see §2)
# All ConvMeta dataclass (see §3)
# All helper functions (see §5)
# SYSTEM_PROMPT (see §7.1)
# TRIGGER_FRAMING (see §7.3)
# TEMPLATE_REGISTRY via extract_template() (see §6)
```

---

## 12. Scoring Strategy — Winning Each Dimension

### Specificity (most important)
- PEER_COMPARISON block is pre-computed and labeled. LLM uses labeled data far more reliably.
- Performance deltas are formatted as "calls: 18 (7d delta: -22%)" — not raw dicts.
- Digest item includes `trial_n`, `source`, and page number in the prompt.
- Fallback also uses specific numbers.

### Category Fit
- Voice block includes tone, vocab_allowed, and taboos.
- Post-validator actively checks for taboo words and rejects the message.
- System prompt explicitly maps category → expected tone with examples.

### Merchant Fit
- Owner first name extracted and used in every message.
- Language detection is per-turn (Devanagari ratio), not just profile-level.
- Active signals listed explicitly: "stale_posts, ctr_below_peer_median."
- Active offers referenced by name.

### Trigger Relevance
- Trigger kind is the first block in the user prompt (ordered for LLM attention).
- Every trigger kind has framing instructions that say "first sentence must name [reason]."
- Phase-specific instructions prevent re-pitching when merchant has already committed.

### Engagement Compulsion
- Social proof is activated by the PEER_COMPARISON labeled field + explicit system prompt rule.
- "Ask the merchant" is activated by explicit rule for 4 specific trigger kinds.
- Single CTA enforced by anti-patterns in system prompt + CTA rule table.
- Effort externalization is in the framing for festival, research_digest, review_theme triggers.

---

## 13. Pre-flight Self-Test Checklist

Before submitting, test locally:

1. `GET /v1/healthz` returns `200 {"status": "ok"}`
2. `POST /v1/context` with same version returns `200 accepted: true` (NOT 409)
3. `POST /v1/context` with lower version returns `409`
4. `POST /v1/tick` with no triggers returns `{"actions": []}`
5. `POST /v1/tick` with an expired trigger skips it
6. `POST /v1/tick` with a merchant that already has an active conv skips it
7. `POST /v1/reply` with an auto-reply string routes correctly
8. `POST /v1/reply` with "let's do it" switches phase to ACTION
9. `POST /v1/reply` with "not interested" returns `action: end`
10. `POST /v1/reply` with an unknown conv_id returns `action: end` (not 500)
11. `POST /v1/teardown` returns `{"status": "ok"}` and clears all state
12. Two ticks for the same merchant only produce 1 action (per-merchant cap)
13. Suppression key format is `{key}:{merchant_id}` (scoped)
14. Message body doesn't repeat previous message in same conversation
15. No taboo words appear in dental category messages

---

## 14. File Structure

```
vera-bot/
├── bot.py                    # Everything — single file per spec
├── conversation_handlers.py  # Optional: extract ConvMeta + reply logic here
├── README.md                 # 1-page approach description
└── submission.jsonl          # 30-line pre-composed test pairs
```

The `submission.jsonl` is pre-populated by running the compose function against all 30 test pairs from the base dataset offline before submission. This ensures the judge has clean outputs even if the live bot has issues during the 60-minute window.

---

## 15. Deployment

```bash
pip install fastapi uvicorn httpx python-dotenv

# Set env vars
export LLM_PROVIDER=anthropic
export LLM_API_KEY=sk-ant-...
export LLM_MODEL=claude-sonnet-4-6

# Run
uvicorn bot:app --host 0.0.0.0 --port 8080

# Expose publicly (for testing)
ngrok http 8080
```

Recommended model: **Claude Sonnet 4.6** (claude-sonnet-4-6) — best instruction-following for JSON output + fast enough to stay within 25s budget. GPT-4o is a solid alternative.

Temperature MUST be 0.0 for deterministic output. The challenge requires this.
