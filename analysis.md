# Vera Bot — Challenge Analysis: What We're Building, What Failed, What We Fix

## 1. What We're Building

We are building a **stateful HTTP server** that acts as Vera — magicpin's AI merchant assistant — better than the real Vera does today. The server receives structured context (about the merchant's category, the specific merchant, an event that triggered the message, and optionally a customer) and must:

1. **Proactively decide** which merchants to message at each tick, and compose those messages.
2. **Handle multi-turn replies** from merchants and customers across a 5-turn simulated conversation window.
3. **Score well on 5 dimensions**: Specificity, Category Fit, Merchant Fit, Trigger Relevance, and Engagement Compulsion.

The test runs for 60 minutes. The judge pushes context, fires ticks, and plays the merchant/customer role. Our bot must respond to every `/v1/reply` within 30 seconds.

The challenge explicitly tells us what the real Vera fails at:
- **Auto-reply detection** — Vera burns 2-3 turns on canned WhatsApp auto-replies.
- **Intent-handoff failures** — Vera asks qualifying questions even after the merchant says "I want to join."
- **Generic copy** — discount-style ("10% off") instead of service+price ("Dental Cleaning @ ₹299").
- **Low engagement frequency** — mostly reminder-style, no curiosity/knowledge-driven nudges.
- **Social proof (#3)** — production Vera barely uses it. The brief says explicitly: *"these families barely fire today and would unlock a lot of engagement."*
- **Asking the merchant (#7)** — same explicit callout.

A bot that nails social proof + asking the merchant levers, on top of solid basics, wins.

---

## 2. What the Current Plan Gets Right

The existing plan (plan.md + approach_summary.md + README.md) establishes a solid skeleton:

✅ **FastAPI with 5 endpoints** — correct architecture, matching the testing brief.  
✅ **In-memory context store** — correct choice for the 60-minute test window.  
✅ **Multi-provider LLM client** — OpenAI, Anthropic, Gemini, DeepSeek, Groq; temperature=0; 25s timeout.  
✅ **Trigger-kind dispatch** — mapping trigger.kind to different prompt framing. This is the right approach.  
✅ **Auto-reply detection** — regex patterns + repeat counter. The concept is right.  
✅ **Intent transition detection** — commitment phrase detection. Correct idea.  
✅ **Post-LLM validation** — URL check, non-empty body, CTA validation. Correct direction.  
✅ **Fallback composer** — safe static messages on LLM failure. Correct defensive design.  
✅ **Suppression key dedup** — preventing re-sends. Correct concept.  
✅ **System prompt with rubric, anti-patterns, CTA rules** — solid foundation.  

---

## 3. What Failed or Is Missing

### 3.1 Critical Structural Gaps (will break scoring severely)

**❌ No `conv_meta` store.**  
This is the single biggest gap. When `/v1/reply` is called, the bot has no memory of what triggered the conversation, what phase it's in, how many turns have been sent, or what the last bot message was. Without `conv_meta`, the bot can't:
- Know which trigger started this conversation (can't look up category/merchant/customer)
- Detect repetition (can't compare to `last_bot_body`)
- Know the conversation phase (can't switch from QUALIFYING to ACTION)
- Track auto-reply count (each reply handler is stateless)

**❌ No `merchant_active_conv` tracking.**  
Without this, the bot can initiate a new conversation with the same merchant while an existing one is in-flight. This is invalid per the testing brief ("Reusing an existing `conversation_id` is invalid here — use `/v1/reply` to continue an existing conversation."). Multiple parallel conversations with the same merchant will confuse the judge and lose points.

**❌ No `merchant_unanswered` counter.**  
The challenge says: "Knowing when to stop — gracefully exit when the merchant signals not-interested or after 3 unanswered nudges." If a merchant never replies to 3 consecutive messages, continuing to message them is penalized. The current plan has no such gate.

**❌ Missing `/v1/teardown` endpoint.**  
The testing brief says the judge may call `POST /v1/teardown` and expects a response. If the bot returns a 404, it's an operational penalty. Simple endpoint, big cost to miss.

**❌ Suppression key not scoped per merchant.**  
The current plan uses a global set of suppression keys. But keys like `"research:dentists:2026-W17"` are category-level — the same key applies to all dentists. If one dentist gets the message, the key gets fired, and no other dentist gets it. The correct format is `{suppression_key}:{merchant_id}`.

**❌ No `expires_at` check in tick.**  
Triggers can expire. If a festival trigger expired 2 days ago, we shouldn't be messaging about it today. The current plan doesn't check this.

### 3.2 High-Leverage Missing Features (will noticeably reduce score)

**❌ No peer gap pre-computation.**  
The user prompt currently dumps raw performance numbers. The LLM must then compute "merchant is 30% below peer median" itself. This is unreliable — LLMs often skip the computation and write generic text. Pre-computing `"CTR 2.1% vs peer 3.0% — 30% BELOW peer median"` and injecting it as a labeled string is far more reliable. This directly affects the Specificity and Engagement Compulsion dimensions.

**❌ No few-shot example in system prompt.**  
The challenge brief literally gives us the gold-standard Dr. Meera example. Including it verbatim as a few-shot example in the system prompt is the highest ROI single addition. The LLM will calibrate format, length, tone, CTA style, and source citation from this one example.

**❌ Owner first-name derivation not implemented.**  
The challenge brief shows "Dr. Meera" salutations. Using the full business name ("Dear Dr. Meera's Dental Clinic") is awkward and scores poorly on merchant fit. We need `extract_first_name()` to strip honorifics and get the first token.

**❌ No conversation phase state machine.**  
Messages in OUTREACH should be different from messages in QUALIFYING (merchant asked a question) vs. ACTION (merchant committed) vs. CLOSING. Currently every reply triggers the same prompt. This means the bot might re-pitch to a merchant who already said yes.

**❌ No per-turn language detection.**  
If a merchant switches to Hindi mid-conversation, the bot should switch too. Currently the bot only reads the static `identity.languages` field, never adapts during the conversation.

**❌ Suppression key set not initialized before per-merchant scope.**  
See 3.1 above — logic error.

**❌ No per-merchant rate limit in tick (max 1 action per merchant per tick).**  
The testing brief states: "only one action per `(merchant_id, conversation_id)` pair per tick." The current plan has a global 20-action cap but doesn't enforce the per-merchant limit.

### 3.3 Prompt Engineering Gaps (will reduce message quality)

**❌ Social proof lever is not explicitly activated.**  
The challenge says this is production Vera's #1 miss. Our system prompt mentions it but doesn't force it. We need to pre-compute the peer gap string and inject it as a labeled field, AND add an explicit instruction: "When the merchant is below peer median, lead with the peer gap."

**❌ "Ask the merchant" lever is not explicitly activated.**  
Same issue — mentioned but not forced. For `curious_ask_due`, `milestone_reached`, `perf_spike` triggers, we should add an explicit instruction to end with a genuine question about their practice.

**❌ Taboo word check missing from post-validator.**  
For dentists: "cure", "guaranteed" in the output should trigger a re-generate. Category voice is scored. Currently we don't enforce taboos in validation.

**❌ Repeat body guard not implemented.**  
The judge explicitly penalizes sending the same body verbatim. We need to store `last_bot_body` in `conv_meta` and check against it before returning.

**❌ Template registry and deterministic param extraction missing.**  
The tick response requires `template_name` and `template_params`. Currently this is a stub. The params should be extracted deterministically from context, not via another LLM call.

### 3.4 The Gemini Approach — What to Take and Ignore

The Gemini document (final_approach_gemini.md) is academically thorough but practically wrong for a hackathon. It proposes multi-agent topology, HITL authorization architecture, and production-grade infrastructure. This is **overengineered for a 60-minute test window**. We should take the conceptual insight (agentic, proactive, event-driven) but ignore the implementation complexity. A single well-designed FastAPI bot with good prompting will beat a multi-agent system that doesn't finish in time.

---

## 4. What the Three Proposed Approaches Agree On

Reading all three (Claude, DeepSeek, Gemini) alongside the original plan, the consensus is clear:

1. **The `conv_meta` store is the #1 missing piece.** All three call it out.
2. **Few-shot example (Dr. Meera message) in system prompt is the #1 prompt addition.** All three call it out.
3. **Pre-computed peer gap string is the #2 prompt addition.** All three call it out.
4. **Phase state machine (OUTREACH → QUALIFYING → ACTION → CLOSING) is needed.** All three call it out.
5. **Suppression key must be scoped per merchant.** All three call it out.
6. **/v1/teardown is missing.** All three call it out.
7. **Max 1 action per merchant per tick.** All three call it out.

---

## 5. What We Are Improving (The Final Plan)

The implementation spec (implementation-spec.md) builds on the correct existing skeleton and adds every missing piece:

### Structural Additions
- `conv_meta` store with full ConvMeta dataclass
- `merchant_active_conv` tracking with proper gate at tick
- `merchant_unanswered` counter with 3-strike gate
- `/v1/teardown` endpoint
- Suppression keys scoped as `{key}:{merchant_id}`
- `expires_at` check in tick
- Max 1 action per merchant per tick gate
- Wait/resume tracking (don't tick merchants in a wait state)

### Prompt Engineering Additions
- Few-shot Dr. Meera example in system prompt (verbatim from brief)
- Pre-computed peer gap string in user prompt as labeled field
- Owner first-name extraction function
- Taboo word check in post-validator (re-generate if found)
- Repeat body guard using `conv_meta.last_bot_body`
- Explicit social proof activation rule in system prompt
- Explicit "ask the merchant" activation rule for specific trigger kinds
- Phase-specific prompting additions (different framing per OUTREACH/QUALIFYING/ACTION/CLOSING)
- Per-turn language detection (Devanagari ratio check)

### Conversation Handler Additions
- Hard-no detection before auto-reply detection (order matters)
- Off-topic detection (LLM one-shot classification)
- Hindi commit phrases ("haan", "kar do", "chalega", "theek hai") in intent commit detector
- Conversation phase transitions properly stored and advanced

### Template Registry
- Full deterministic registry mapping trigger.kind → (template_name, param_filler_fn)
- No LLM calls for param extraction

### Scoring Strategy
- We deliberately fire social proof and "ask the merchant" levers aggressively — the judge expects them
- Every message names the trigger reason in sentence 1 or 2 (Trigger Relevance)
- Every message uses owner first name + language preference (Merchant Fit)
- Every message cites source for research/compliance items (Specificity)
- CTA is always the last line, always a single ask (Engagement Compulsion)

---

## 6. What We Are NOT Doing (Deliberate Simplifications)

- **No RAG / vector DB** — Full digest items go into the prompt. At the scale of 10-20 digest items per category, this works perfectly. Adding retrieval would add latency and complexity with no benefit in the test window.
- **No multi-agent architecture** — Single composer. Simpler, faster, more reliable.
- **No streaming** — Synchronous LLM calls. Simpler, sufficient for 30s budget.
- **No database** — In-memory dicts. Right choice for 60-minute window.
- **No background warming** — Context is always fresh from last `/v1/context` push.

---

## 7. The Score-Maximizing Insight

The challenge explicitly tells us what production Vera misses. The judge will score our bot against those exact misses. Our bot will:

1. **Always pre-compute the peer gap** and use it when CTR/rating/reviews are below peer median.
2. **Always ask the merchant a genuine question** on `curious_ask_due`, `milestone_reached`, `perf_spike`, and `research_digest` triggers when no stronger lever applies.
3. **Always cite sources** — "JIDA Oct 2026, p.14" not "recent research."
4. **Always use service+price**, never generic discounts — "Dental Cleaning @ ₹299" not "Flat 20% off."
5. **Always use owner first name** — "Dr. Meera" not "Dr. Meera's Dental Clinic."

These five rules, enforced in both the system prompt and post-validator, will push every message above the average submission threshold.
