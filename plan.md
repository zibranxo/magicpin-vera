# Plan — Vera AI Bot Implementation

## Architecture
```
FastAPI HTTP Server (bot.py)
├── In-memory context store: {(scope, context_id): {version, payload}}
├── In-memory conversation store: {conversation_id: [turns]}
├── LLM Composer: prompt dispatch by trigger.kind
│   ├── System prompt: static rules + anti-patterns + 5-dim rubric
│   └── User prompt: 4 contexts + trigger-kind-specific framing
├── Auto-reply detector: regex + repeat counter
└── Post-LLM validator: URL check, empty body, CTA presence
```

## Step-by-Step Plan

### 1. HTTP Server Skeleton (bot.py)
- FastAPI app with 5 endpoints matching testing brief §2
- In-memory dicts for contexts + conversations
- Configuration via env vars (LLM_PROVIDER, LLM_API_KEY, LLM_MODEL)
- Support: openai, anthropic, gemini, deepseek, groq

### 2. LLM Client Abstraction
- Abstract `LLMClient` with `complete(prompt, system_prompt) -> str`
- Implementations: OpenAI, Anthropic, Gemini, DeepSeek, Groq
- Temperature=0 for deterministic output

### 3. System Prompt (static, one for all)
- Vera's role, 4-context framework basics
- 5-dimension scoring rubric as composition rules
- Anti-patterns to avoid (no generic offers, no multiple CTAs, no URLs, no fabrication, no long preambles)
- Compulsion lever catalog: specificity, loss aversion, social proof, effort externalization, curiosity, reciprocity, asking the merchant, binary commitment
- Language rules: match merchant.languages, hi-en mix OK, use owner first name
- Single CTA rule: binary YES/STOP for action triggers, open_ended for info triggers, none for pure-info
- No URLs in body
- Send_as rule: "vera" for merchant-facing, "merchant_on_behalf" for customer-facing
- Output format: JSON with body, cta, rationale

### 4. Trigger-Kind Prompt Dispatch
Map trigger.kind → specific framing instructions:
| Trigger Kind | Framing |
|---|---|
| research_digest | Peer knowledge share; cite source; "worth a look"; offer to pull abstract |
| regulation_change / compliance | Urgency; deadline; audit action; concrete steps |
| recall_due (customer) | Gentle reminder; specific date gap; slot offer; real price; language match |
| perf_dip | Concern framing; peer benchmark comparison; actionable fix offer |
| perf_spike | Celebrate; ask what's working; suggest leverage |
| renewal_due | Loss aversion; days remaining; what they lose |
| festival_upcoming | Opportunity timing; seasonal hook; category-specific content |
| curious_ask_due | Low-stakes question; ask-the-merchant lever; offer reciprocity |
| milestone_reached | Celebrate; suggest leverage; ask what they'd like next |
| dormant_with_vera | Gentle re-engagement; show value; curiosity hook |
| competitor_opened | Competitive awareness; offer help to differentiate |
| review_theme_emerged | Actionable insight from reviews; concrete quote |
| appointment_tomorrow (customer) | Confirmation; details; easy reschedule |
| customer_lapsed_soft/hard (customer) | Warm winback; no judgment; specific offer; easy CTA |
| chronic_refill_due (customer) | Precise; molecule names; total+ savings; delivery details |

### 5. Composer Function
```
compose(category, merchant, trigger, customer?) -> {body, cta, send_as, suppression_key, rationale, template_name, template_params}
```
- Resolve category from merchant.category_slug
- Build user prompt: serialize all contexts, include trigger-kind framing
- Call LLM with system + user prompt
- Parse JSON response
- Validate: no URLs, non-empty body, valid CTA, no hallucination markers
- Fallback: if LLM fails, return templated message from rules

### 6. Auto-Reply Detection (in /v1/reply)
- Check message against known auto-reply patterns (regex)
- Track repeat count: same message 3+ times → exit
- Patterns: "Thank you for contacting", "Aapki jaankari ke liye", "automated assistant", "team tak pahuncha"
- On detection: try once with explicit flag, then wait, then exit

### 7. Intent Transition Detection (in /v1/reply)
- If merchant message contains explicit commitment phrases ("let's do it", "go ahead", "yes please", "I want to join")
- Switch from qualifying/info mode to action mode
- Don't ask another qualification question

### 8. Post-LLM Validation
- Check body for URLs → strip or fail
- Check body non-empty
- Check CTA is one of: binary_yes_no, open_ended, none, multi_choice_slot
- Check send_as is vera or merchant_on_behalf
- Check for hallucination keywords not in contexts
- If validation fails, regenerate with stricter prompt

### 9. /v1/tick Logic
- Filter available_triggers: only those in context store + not suppressed + have valid merchant
- Rate limit: max 20 actions
- Priority: higher urgency first
- Dedup: skip if suppression_key already used in this test window
- Build actions list, return

### 10. /v1/reply Logic
- Load conversation history
- Detect auto-reply → appropriate routing
- Detect intent transition → switch mode
- Detect hard no / frustration → end
- Detect off-topic → polite redirect
- Otherwise: compose normal follow-up

## Key Heuristics
- **Always use owner_first_name** in salutation if present
- **Always cite source** for research/compliance items (JIDA p.14, DCI circular)
- **Always include specific numbers** from merchant context (not "increase sales" but "calls dropped 40%")
- **Service+price** over discount: "Dental Cleaning @ ₹299" > "20% off"
- **Single next step** in last sentence; CTA must be the final line
- **Language match**: check merchant.identity.languages; if "hi" present, use hi-en mix
- **Customer-facing**: honor customer.identity.language_pref; use name; respect preferences

## Fallback Behavior
- LLM unavailable → return empty actions[]
- LLM produces invalid JSON → retry once with "return valid JSON only"
- LLM times out → log and skip
- No category context for merchant → skip that trigger
- Missing required fields in output → fill with sensible defaults (cta=open_ended, send_as=vera)

## What NOT to Do
- Don't include URLs in body
- Don't use generic discount language ("X% off")
- Don't ask multiple CTAs in one message
- Don't fabricate data not in contexts
- Don't reintroduce Vera after first message in conversation
- Don't send same message twice in same conversation
- Don't use promotional tone for clinical categories (dentists)
- Don't ignore language preferences
- Don't send >20 actions per tick

## Test Strategy
- Run judge_simulator.py locally with different LLM providers
- Test all trigger kinds manually
- Test auto-reply detection with canned messages
- Test intent transition with "let's do it" type replies
- Verify idempotency of /v1/context
- Verify timeout handling (30s budget)