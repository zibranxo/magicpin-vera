# Vera Bot — Final Approach (Top-to-Bottom)

**Last updated**: 2026-05-02  
**Status**: Authoritative — supersedes plan.md, approach_summary.md, README.md  
**Legend**: ✅ Already planned/implemented | ⚠️ Partially done / needs fix | ❌ Missing entirely

---

## 0. What This Document Is

A ground-up description of the complete solution — architecture, state, composition, conversation handling, and scoring strategy. Each section marks what's already in your plan vs. what needs to be added or fixed.

---

## 1. The Problem (Restated for Clarity)

You're building a stateful HTTP server that:
1. Accepts pushed contexts (category, merchant, trigger, customer) across the test window.
2. At each tick, decides proactively which merchants to message and generates those messages.
3. Handles merchant/customer replies in multi-turn conversations (up to 5 turns per convo).
4. Scores on 5 dimensions: Specificity, Category Fit, Merchant Fit, Trigger Relevance, Engagement Compulsion.

The **scoring delta** (what separates a winner from a middle-tier submission) comes from:
- Social proof anchoring (explicitly flagged as production Vera's biggest miss)
- "Ask the merchant" lever (also flagged as a miss)
- Clean multi-turn conversation flow — especially auto-reply detection and intent transition
- Adapting to mid-test context injections (new digest items, updated perf numbers, new triggers)
- Restraint — not spamming; the judge rewards selective, high-quality sends

---

## 2. Architecture

```
FastAPI HTTP Server (bot.py)
│
├── State Layer (in-memory)
│   ├── contexts: {(scope, context_id): {version, payload}}
│   ├── conv_store: {conv_id: [turns]}           # raw turn log
│   ├── conv_meta: {conv_id: ConvMeta}           # ← CRITICAL, see §4
│   ├── suppression_keys: set[str]               # fired across full test window
│   ├── merchant_active_conv: {merchant_id: conv_id | None}
│   └── merchant_unanswered: {merchant_id: int}  # consecutive unanswered count
│
├── Composer
│   ├── System prompt (static: rubric, anti-patterns, few-shot example, lever rules)
│   ├── User prompt builder (dynamic: 4 contexts + pre-computed comparison strings)
│   ├── Trigger-kind dispatch (framing instructions per kind)
│   └── Post-LLM validator (CTA check, empty body guard, hallucination markers)
│
├── Multi-turn Handler
│   ├── Auto-reply detector (regex + repeat counter)
│   ├── Intent transition detector (commitment phrase heuristic)
│   ├── Hard-no detector (opt-out phrase matching)
│   ├── Language switcher (per-turn Devanagari detection)
│   └── Phase state machine (OUTREACH → QUALIFYING → ACTION → CLOSING)
│
└── Template Registry
    └── trigger_kind → {template_name, param_extractor}
```

✅ FastAPI + in-memory: already planned  
✅ LLM client abstraction (multi-provider): already planned  
✅ Trigger-kind dispatch: already planned  
✅ Auto-reply detection: already planned  
✅ Intent transition: already planned  
✅ Post-LLM validation: already planned  
❌ `conv_meta` store: missing  
❌ `merchant_active_conv` tracking: missing  
❌ `merchant_unanswered` tracking: missing  
❌ Template registry: missing  
⚠️ Language switcher: static (only reads profile), needs per-turn detection  

---

## 3. Endpoints

All 5 required endpoints. Plus one more.

| Endpoint | Status | Notes |
|---|---|---|
| `GET /v1/healthz` | ✅ | Counts contexts by scope |
| `GET /v1/metadata` | ✅ | Static bot identity |
| `POST /v1/context` | ✅ | Idempotent by (scope, context_id, version) |
| `POST /v1/tick` | ⚠️ | Logic needs fixes (see §5) |
| `POST /v1/reply` | ⚠️ | Needs conv_meta lookup (see §6) |
| `POST /v1/teardown` | ❌ | Missing — wipes all in-memory state. Judge may call this; missing it is an operational penalty |

### /v1/context — the one subtle rule
- Same version → return `200 accepted: true` (idempotent, not a conflict)
- Lower version than stored → return `409 stale_version`
- Higher version → replace, return `200 accepted: true`

✅ Planned correctly.

---

## 4. State Management (The Missing Piece)

This is the biggest structural gap in your plan.

### 4.1 ConvMeta — what must be stored at tick time

```python
@dataclass
class ConvMeta:
    conv_id: str
    merchant_id: str
    trigger_id: str
    customer_id: str | None
    category_slug: str          # so /v1/reply can look up category without re-deriving
    phase: str                  # OUTREACH | QUALIFYING | ACTION | CLOSING
    turns_sent: int             # how many bot messages sent
    last_bot_body: str          # for anti-repetition
    initiated_at: str           # ISO timestamp
    auto_reply_count: int       # consecutive auto-replies seen
    wait_until: str | None      # if action=wait was returned, when it expires
```

At `/v1/tick`, before returning an action, store `conv_meta[conv_id] = ConvMeta(...)`.  
At `/v1/reply`, load `conv_meta[conv_id]` to reconstruct full context.

### 4.2 merchant_active_conv

```python
merchant_active_conv: dict[str, str | None] = {}
# merchant_id → conv_id (or None)
```

**At tick**: before generating an action for merchant X, check `merchant_active_conv[X]`. If a conv_id is set, check if that conversation is resolved (ended, or wait expired). If still active → skip this merchant in tick entirely (don't start a new conversation).

**At reply**: when action=`end`, set `merchant_active_conv[merchant_id] = None`.

### 4.3 merchant_unanswered

```python
merchant_unanswered: dict[str, int] = {}
```

**At tick**: if bot generates an action for merchant X, increment `merchant_unanswered[X]`.  
**At reply**: if the merchant's reply is real (not auto-reply, not empty), reset `merchant_unanswered[X] = 0`.  
**At tick (gate check)**: if `merchant_unanswered[X] >= 3` → skip this merchant. Don't send. Restraint wins points.

---

## 5. Tick Logic (Fixed)

Current plan has the right skeleton but wrong logic. Here's the corrected flow:

```
POST /v1/tick
│
├── 1. Parse available_triggers list
├── 2. For each trigger_id:
│   a. Load trigger context: contexts[("trigger", trigger_id)]
│   b. Check expires_at → skip if expired                        ← ❌ missing in plan
│   c. Check suppression_key in suppression_keys set → skip if fired already
│   d. Resolve merchant_id from trigger payload
│   e. Load merchant context → skip if missing
│   f. Resolve category_slug from merchant.category_slug
│   g. Load category context → skip if missing
│   h. Load customer context if trigger.customer_id set
│   i. Check merchant_active_conv[merchant_id] → skip if active ← ❌ missing in plan
│   j. Check merchant_unanswered[merchant_id] >= 3 → skip       ← ❌ missing in plan
│   k. Build priority score: urgency × engagement_multiplier
│       (engagement_multiplier: 1.5 if merchant replied in last 7d, 1.0 otherwise)
│   l. Add to candidate list
│
├── 3. Sort candidates by priority score (descending)
├── 4. Cap at 20 (max per tick) AND max 1 per merchant           ← ⚠️ plan only has total cap
├── 5. For each candidate:
│   a. Build user prompt (see §7)
│   b. Call LLM
│   c. Validate output (see §8)
│   d. Generate conv_id
│   e. Store conv_meta[conv_id]
│   f. Set merchant_active_conv[merchant_id] = conv_id
│   g. Add suppression_key to suppression_keys set
│   h. Append to actions[]
│
└── 6. Return {"actions": actions}
```

**One action per merchant per tick** is the most important guard. The judge rewards restraint.

---

## 6. Reply Logic (Fixed)

Current plan is thin here. The full flow:

```
POST /v1/reply
│
├── 1. Load conv_meta[conv_id]
│   → If missing: return action=end (unknown conversation)
│
├── 2. Load full contexts using conv_meta:
│   category = contexts[("category", conv_meta.category_slug)]
│   merchant = contexts[("merchant", conv_meta.merchant_id)]
│   trigger = contexts[("trigger", conv_meta.trigger_id)]
│   customer = contexts[("customer", conv_meta.customer_id)] if set
│
├── 3. Detect message type (in order):
│
│   a. Hard no? ("not interested", "band karo", "stop", "unsubscribe")
│      → action=end. Set merchant_active_conv=None.
│
│   b. Auto-reply? (regex match against known patterns)
│      → conv_meta.auto_reply_count += 1
│      → If count == 1: respond once with low-friction hook ("Reply YES if you want to continue")
│      → If count == 2: action=wait, wait_seconds=86400 (24h backoff)
│      → If count >= 3: action=end. Set merchant_active_conv=None.
│
│   c. Intent commit? ("let's do it", "go ahead", "yes", "haan", "kar do", "start")
│      → Set conv_meta.phase = ACTION
│      → Compose action-mode message (stop qualifying, start executing)
│
│   d. Off-topic question? (detected by LLM or keyword heuristic)
│      → Polite redirect: acknowledge + pivot back to topic
│
│   e. Normal engaged reply:
│      → Advance conversation state machine (see §9)
│      → Compose next message
│
├── 4. Reset merchant_unanswered[merchant_id] = 0 if reply is real (not auto-reply)
│
├── 5. Validate output, return {action, body, cta, rationale}
│   → On action=end: set merchant_active_conv[merchant_id] = None
```

---

## 7. The Composer — Prompts

This is where you win or lose on the 5 scoring dimensions.

### 7.1 System Prompt (static, sent once per LLM call)

Structure:

```
ROLE
You are Vera, magicpin's AI assistant for local Indian merchants. You compose
WhatsApp messages on behalf of magicpin. You NEVER introduce yourself after
the first turn of a conversation. You write the way a knowledgeable colleague
would — not a salesperson.

SCORING RUBRIC (you will be evaluated on all 5):
1. SPECIFICITY: anchor every message on a concrete, verifiable fact — a number,
   date, headline, source citation. "10% off" = 0 points. "CTR 2.1% vs peer 3.0%" = full points.
2. CATEGORY FIT: match the voice, vocabulary, and tone of the merchant's vertical.
   Dentists = peer/clinical. Salons = friendly/aspirational. Never promotional
   tone for clinical categories.
3. MERCHANT FIT: personalize to this specific merchant's data — their actual numbers,
   their actual offers, their conversation history. If the merchant speaks Hindi,
   use hi-en mix.
4. TRIGGER RELEVANCE: the message must clearly answer "why am I getting this now?"
   Every message has a specific reason. Name it explicitly.
5. ENGAGEMENT COMPULSION: the merchant should want to reply. Use ONE of: specificity
   hook, loss aversion, social proof, effort externalization, curiosity, reciprocity,
   asking the merchant. End with a single binary CTA or open question — never multiple.

ANTI-PATTERNS (automatic score reduction):
- Generic discounts ("Flat 20% off") when service+price is available ("Cleaning @ ₹299")
- Multiple CTAs in one message
- Long preamble ("I hope you're doing well. I'm reaching out today to...")
- Re-introducing yourself after turn 1
- Hallucinating data not in the provided contexts
- Sending the same body as a previous turn in this conversation
- Promotional hype for clinical categories ("AMAZING DEAL!")

CTA RULES:
- action triggers (recall_due, perf_dip, renewal_due, competitor_opened): binary YES/STOP
- information triggers (research_digest, regulation_change, curious_ask_due): open_ended question
- pure info with no ask needed: cta = "none"
- customer booking flows: multi_choice_slot is allowed

URLS: include ONLY when they add clear value (e.g., link to JIDA article for research_digest).
Do not include URLs for promotional or sales-oriented messages.

SEND_AS:
- trigger.scope = "merchant" → send_as = "vera"
- trigger.scope = "customer" → send_as = "merchant_on_behalf"

OUTPUT FORMAT — return valid JSON only, no markdown:
{
  "body": "...",
  "cta": "open_ended" | "binary_yes_no" | "none" | "multi_choice_slot",
  "send_as": "vera" | "merchant_on_behalf",
  "rationale": "Trigger: [kind] | Anchor: [specific data used] | Lever: [lever name]",
  "template_name": "vera_[kind]_v1",
  "template_params": ["param1", "param2"]
}

--- FEW-SHOT EXAMPLE (the bar to clear) ---

INPUTS:
Category: dentists | voice=peer/clinical | peer_stats: avg_ctr=0.030 (South Delhi solo)
Merchant: Dr. Meera, Lajpat Nagar Delhi | CTR=2.1% (BELOW peer by 30%) | high_risk_adult_cohort | 78 lapsed patients
Trigger: research_digest | urgency=2 | top item: "JIDA Oct 2026 p.14 — 3-mo fluoride recall cuts caries 38% vs 6-mo (n=2,100, high-risk adults)"

OUTPUT:
{
  "body": "Dr. Meera, JIDA's Oct issue landed. One item relevant to your high-risk adult patients — 2,100-patient trial showed 3-month fluoride recall cuts caries recurrence 38% better than 6-month. Worth a look (2-min abstract). Want me to pull it + draft a patient-ed WhatsApp you can share? — JIDA Oct 2026 p.14",
  "cta": "open_ended",
  "send_as": "vera",
  "rationale": "Trigger: research_digest | Anchor: JIDA Oct 2026 p.14, 38% reduction, 2100-patient trial | Lever: reciprocity + curiosity",
  "template_name": "vera_research_digest_v1",
  "template_params": ["Dr. Meera", "JIDA Oct 2026", "3-month fluoride recall, caries -38%"]
}
--- END FEW-SHOT ---
```

✅ Rubric, anti-patterns, CTA rules: already in plan  
❌ Few-shot example: missing from plan — this is the highest-leverage addition  
⚠️ URL rule: plan says "no URLs" — actually wrong; should be "URL when it adds value"  
❌ Structured rationale format: plan treats rationale as free text  

### 7.2 User Prompt (dynamic, built per composition)

Build in this order (most action-relevant first):

```
=== WHY NOW — TRIGGER ===
kind: {trigger.kind}
urgency: {trigger.urgency}/5
scope: {trigger.scope}
{trigger-kind-specific framing — see §7.3}
{relevant trigger payload fields}

=== THIS MERCHANT ===
name: {merchant.identity.name}
owner_first_name: {derived from name — split on space, take first word after "Dr." if present}
locality: {merchant.identity.locality}, {merchant.identity.city}
language: {merchant.identity.languages}
subscription: {merchant.subscription.status}, {merchant.subscription.days_remaining}d remaining

PERFORMANCE (30d):
views={merchant.performance.views}, calls={merchant.performance.calls},
CTR={merchant.performance.ctr:.1%}, directions={merchant.performance.directions}
7d trend: views {merchant.performance.delta_7d.views_pct:+.0%}, calls {merchant.performance.delta_7d.calls_pct:+.0%}

PEER COMPARISON (pre-computed, do not skip):        ← ❌ this block is missing in plan
{peer_gap_string}   # e.g. "CTR 2.1% vs peer 3.0% — 30% BELOW peer median"

ACTIVE OFFERS: {merchant.offers filtered to status=active}
SIGNALS: {merchant.signals joined}
CUSTOMER AGGREGATE: {merchant.customer_aggregate}

CONVERSATION HISTORY (last 3 turns):
{last 3 turns from conv_meta or merchant.conversation_history}

=== CATEGORY VOICE ===
vertical: {category.slug}
tone: {category.voice.tone}
allowed_vocab: {category.voice.vocab_allowed}
taboos (NEVER USE): {category.voice.taboos}
peer_stats: {category.peer_stats}
seasonal note: {relevant seasonal_beat if month matches}
trend signals: {category.trend_signals if relevant}

=== RELEVANT DIGEST ITEM ===        ← only 1 item, not all
{digest item matching trigger.payload.top_item_id}

=== CUSTOMER (if scope=customer) ===
name: {customer.identity.name}
state: {customer.state}
last_visit: {customer.relationship.last_visit}
services: {customer.relationship.services_received}
language_pref: {customer.identity.language_pref}
preferred_slots: {customer.preferences.preferred_slots}
consent_scope: {customer.consent.scope}

=== CONVERSATION STATE ===
phase: {conv_meta.phase if exists, else OUTREACH}
turns_sent: {conv_meta.turns_sent if exists, else 0}
last_bot_body: {conv_meta.last_bot_body if exists — DO NOT REPEAT THIS}
```

The **PEER COMPARISON** block is the most important addition. Pre-compute it before building the prompt:

```python
def compute_peer_gap(merchant_ctr, peer_ctr):
    if peer_ctr and merchant_ctr:
        gap_pct = (merchant_ctr - peer_ctr) / peer_ctr
        direction = "ABOVE" if gap_pct > 0 else "BELOW"
        return f"CTR {merchant_ctr:.1%} vs peer {peer_ctr:.1%} — {abs(gap_pct):.0%} {direction} peer median"
    return "peer comparison unavailable"
```

Do the same for reviews, rating, etc. These pre-computed strings are what enable social proof to fire reliably.

### 7.3 Trigger-Kind Framing (per-kind instructions injected into WHY NOW block)

| Trigger Kind | Framing Instruction |
|---|---|
| `research_digest` | "Share this as a peer knowledge update. Cite the source. Frame as 'worth a look.' Offer to pull the abstract or draft a patient-ed message. Use curiosity lever." |
| `regulation_change` / `compliance` | "Flag urgency. Name the regulation and deadline explicitly. Offer concrete next steps. Use loss aversion." |
| `recall_due` | "Gentle recall — name the patient, time since last visit, real slots with dates and times, real price. Honor language preference. CTA: multi_choice_slot." |
| `perf_dip` | "Name the specific metric that dropped and by how much vs peer. Frame as concern, offer one actionable fix. Use loss aversion." |
| `perf_spike` | "Celebrate with a specific number. Ask what's working. Suggest leveraging it. Use reciprocity (I noticed this for you)." |
| `renewal_due` | "Loss aversion: name exactly what they lose and when. Days remaining. Binary YES/STOP." |
| `festival_upcoming` | "Name the festival and date. Category-specific opportunity. Offer a specific content piece or campaign draft. Ask for YES/STOP." |
| `curious_ask_due` | "Ask the merchant one specific, low-stakes question about their practice. Examples: 'What's the most common patient question this month?' / 'Which treatment gets you the most repeat visits?' Use lever #7 (asking the merchant)." |
| `milestone_reached` | "Celebrate with the specific milestone number. Ask what they'd like to leverage next. Use social proof (you're now ahead of X% of peers)." |
| `dormant_with_vera` | "Re-engage with a curiosity hook or a value-add (something useful you noticed). Don't mention the dormancy period. Use reciprocity." |
| `competitor_opened` | "Voyeur hook: name distance and category. Offer to help differentiate. Use specificity + curiosity." |
| `review_theme_emerged` | "Quote the pattern (not individual review). Name the opportunity/risk it signals. Offer a concrete next step." |
| `appointment_tomorrow` | "Confirmation message: patient name, date, time, what's happening. Easy reschedule CTA." |
| `customer_lapsed_soft` | "Warm, no-judgment winback. Name time since last visit. Specific offer + slot. Language match. binary_yes_no." |
| `customer_lapsed_hard` | "Softer than lapsed_soft. Acknowledge the gap. Lead with value (new offer, new service). Ask a question rather than a hard CTA." |
| `chronic_refill_due` | "Precise: molecule names, dosage, total savings, delivery option. This is clinical — no hype." |

✅ This dispatch table: already in plan (correctly)  

---

## 8. Post-LLM Validation (Fixed)

```python
def validate(output: dict, conv_meta: ConvMeta | None) -> dict:
    # 1. JSON parse — if fail, retry once with "return valid JSON only"
    # 2. body non-empty — if empty, use fallback
    # 3. cta in allowed enum — if not, default to open_ended
    # 4. send_as in {vera, merchant_on_behalf} — default to vera
    # 5. body != conv_meta.last_bot_body — if same, regenerate with "do not repeat" instruction
    # 6. Taboo words check — if category taboo found in body, regenerate
    # 7. Hallucination check — if body mentions a specific number/name not in any context,
    #    flag and regenerate
    # 8. URL handling — DO NOT strip all URLs. Only strip URLs that appear in
    #    promotional/sales messages. Keep URLs in research_digest, compliance contexts.
    return cleaned_output
```

⚠️ URL stripping: plan strips all URLs — wrong. Fix to context-aware stripping.  
✅ JSON, empty body, CTA enum: already in plan  
❌ Taboo word check: not in plan  
❌ Repeat body check against conv_meta.last_bot_body: not in plan  

---

## 9. Conversation Phase State Machine

```
OUTREACH → QUALIFYING → ACTION → CLOSING
```

| Phase | What bot does | Transition trigger |
|---|---|---|
| OUTREACH | First touch — compelling hook with single CTA | Merchant replies |
| QUALIFYING | Gather intent / answer questions | Merchant shows intent commit |
| ACTION | Execute the action (post update, set up campaign, draft content) | Action complete or merchant satisfied |
| CLOSING | Summarize what was done, set next expectation | End of conversation |

**Stored in `conv_meta.phase`.** Updated in `/v1/reply` handler.

**Phase-specific prompting additions:**
- OUTREACH: "This is the first message. Use a strong hook. Don't over-explain."
- QUALIFYING: "The merchant has replied. Answer their question or ask one follow-up. Don't re-pitch."
- ACTION: "The merchant is committed. Stop qualifying. Execute. Tell them what you've done or will do."
- CLOSING: "Wrap up cleanly. Summarize the value delivered. Set a clear next expectation."

✅ Concept exists in plan  
❌ Concrete phase definitions and prompt additions: not in plan  

---

## 10. Template Registry (Missing from Plan)

For first-touch messages, the tick response needs `template_name` and `template_params`. Define a fixed registry:

```python
TEMPLATE_REGISTRY = {
    "research_digest":    ("vera_research_digest_v1",   ["owner_name", "source", "key_stat"]),
    "regulation_change":  ("vera_compliance_alert_v1",  ["owner_name", "regulation", "deadline"]),
    "perf_dip":           ("vera_perf_concern_v1",      ["owner_name", "metric", "peer_comparison"]),
    "perf_spike":         ("vera_milestone_v1",         ["owner_name", "metric", "value"]),
    "renewal_due":        ("vera_renewal_alert_v1",     ["owner_name", "days_remaining", "plan"]),
    "festival_upcoming":  ("vera_festival_v1",          ["owner_name", "festival", "date"]),
    "curious_ask_due":    ("vera_curiosity_v1",         ["owner_name", "question"]),
    "recall_due":         ("merchant_recall_v1",        ["patient_name", "months_since", "slot_options"]),
    "customer_lapsed_soft": ("merchant_winback_v1",     ["patient_name", "offer", "slot"]),
    "appointment_tomorrow": ("merchant_appt_confirm_v1",["patient_name", "date", "time"]),
    # default for any unrecognized kind:
    "_default":           ("vera_generic_v1",           ["owner_name", "topic"]),
}
```

After LLM composition, extract `template_params` from the body using the slot positions. Simple string extraction — not another LLM call.

❌ This entire piece is missing from plan.

---

## 11. Suppression Key Strategy

```python
# Global set for the test window
suppression_keys: set[str] = set()

# At tick, before processing:
if trigger.suppression_key in suppression_keys:
    skip  # already fired in this test window

# After successfully generating action:
suppression_keys.add(trigger.suppression_key)
```

Suppression keys from the dataset look like `"research:dentists:2026-W17"` — they're shared across merchants for the same weekly digest, meaning you only send each digest item once per merchant (not once total). So the key in practice is `{suppression_key}:{merchant_id}`:

```python
effective_key = f"{trigger.suppression_key}:{merchant_id}"
```

⚠️ Plan has suppression key set but doesn't scope it per merchant.

---

## 12. Scoring Strategy — How to Win Each Dimension

### Specificity (most important dimension)
- Pre-compute the peer gap string and inject explicitly
- Use exact numbers from performance: "calls dropped from 23 to 18 (-22%)" not "calls went down"
- Always cite digest sources: "JIDA Oct 2026 p.14" not "recent research"
- For customer messages: always include actual slot times, actual prices

### Category Fit
- Inject taboos as a checklist the LLM must verify against
- For dentists: system prompt explicitly says "no 'cure', no 'guaranteed', peer/clinical tone"
- Use `voice.vocab_allowed` as a "preferred terms" list

### Merchant Fit
- Owner first name (derived: split `identity.name`, take first token after honorific)
- Language: check `identity.languages`, include hi-en mix if "hi" present
- Per-turn language detection: if last merchant message is >30% Devanagari → boost Hindi next turn
- Reference their specific offers by name ("your Dental Cleaning @ ₹299")
- Reference their specific signals ("your stale_posts signal shows 22 days since last post")

### Trigger Relevance
- Every message must name the trigger reason in the first or second sentence
- research_digest → "JIDA Oct issue landed"
- perf_dip → "Your calls dropped 22% this week"
- competitor_opened → "A new dentist opened 1.3km from you on GBP"

### Engagement Compulsion
- Social proof: use pre-computed peer gap string → "You're 30% below peer CTR"
- Ask the merchant: for curious_ask_due, milestone, perf_spike → end with a genuine question
- Single binary CTA in the last sentence — never in the middle
- Effort externalization: "I've drafted the post — just say go"

---

## 13. What's NOT Implemented Yet (Master Checklist)

### Critical (must implement for any decent score)
- [ ] `conv_meta` store and population at tick time
- [ ] `merchant_active_conv` tracking (gate in tick)
- [ ] `merchant_unanswered` tracking (gate in tick after 3 consecutive)
- [ ] `expires_at` check in tick (skip expired triggers)
- [ ] Suppression key scoped per merchant: `{key}:{merchant_id}`
- [ ] Template registry (template_name + template_params extraction)
- [ ] `POST /v1/teardown` endpoint
- [ ] Few-shot example in system prompt (Appendix A's Dr. Meera message)
- [ ] PEER COMPARISON pre-computed string in user prompt
- [ ] URL rule fix in validator (not blanket-strip)

### High leverage (meaningful score improvement)
- [ ] Per-merchant per-tick rate limit (max 1 action per merchant per tick)
- [ ] Digest item selector (use `top_item_id` instead of dumping all items)
- [ ] Conversation phase state machine (OUTREACH/QUALIFYING/ACTION/CLOSING)
- [ ] Per-turn language detection (Devanagari ratio check)
- [ ] Structured rationale format ("Trigger: X | Anchor: Y | Lever: Z")
- [ ] Taboo word check in post-validator
- [ ] Repeat body guard using conv_meta.last_bot_body
- [ ] Owner first name derivation from merchant.identity.name

### For top-10 replay test (Phase 4 extra credit)
- [ ] Wait/resume tracking (don't initiate for merchants in wait state)
- [ ] Off-topic question handling (polite redirect)
- [ ] 3-unanswered message → graceful stop
- [ ] Phase-specific prompting (different instructions per conv phase)
- [ ] Intent commit detection from Hindi phrases ("haan", "kar do", "chalega")

---

## 14. Fallback Behavior (Already Mostly Good)

When LLM fails or times out:

```python
def fallback_compose(merchant, trigger, category):
    # Tier 1: use trigger-specific template with real data
    if trigger.kind == "renewal_due":
        days = merchant.subscription.days_remaining
        name = extract_first_name(merchant.identity.name)
        return f"{name}, aapka Pro plan {days} din mein expire ho raha hai. Renew karen to features active rahenge. Reply YES to renew."
    
    if trigger.kind == "perf_dip":
        metric = trigger.payload.get("metric", "performance")
        return f"Aapke {metric} mein is hafte thodi girawat aayi hai. Main details pull kar sakti hoon — dekhen?"
    
    # Tier 2: generic safe message
    name = extract_first_name(merchant.identity.name)
    return f"{name}, Vera here — kuch useful update hai aapke account ke baare mein. Reply karo to jaano?"
```

✅ Fallback concept: already in plan  
⚠️ Fallback quality: plan's fallback calculates days/dips (good) but should also do first-name extraction and language matching  

---

## 15. LLM Configuration

| Parameter | Value | Reason |
|---|---|---|
| temperature | 0.0 | Determinism required by challenge |
| max_tokens | 400 | WhatsApp messages are short; caps cost |
| timeout | 25s | 30s hard limit from judge; 5s buffer |
| model | Claude Sonnet 4 or GPT-4o | Best instruction-following for JSON output |
| retry on fail | 1 retry with "return valid JSON only" | Don't loop — timeout risk |

✅ Temperature=0, timeout, retry: already in plan  

---

## 16. The One Thing That Separates Winners

The challenge brief explicitly says:
> "Production Vera's biggest miss is #3 social proof and #7 asking the merchant — these families barely fire today and would unlock a lot of engagement."

The AI judge will score these higher than anything else, because they're explicitly the stated problem.

**Social proof fires when**: you pre-compute the peer gap string and inject it as a labeled field (not buried in raw numbers). The LLM will use labeled data far more reliably than it will compute comparisons from raw values.

**Asking the merchant fires when**: `curious_ask_due` trigger has specific framing (listed above), AND you add a secondary rule: on `research_digest` and `milestone_reached`, if there's no stronger lever, end with a genuine question about the merchant's practice.

These two changes, plus the few-shot example, are the highest ROI additions to your plan.
