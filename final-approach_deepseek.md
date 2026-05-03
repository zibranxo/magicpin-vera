# **Final Approach: Vera AI Bot (`final-approach.md`)**

## **1\. Architecture Overview**

text

1. FastAPI HTTP Server (bot.py)  
2. ├── In‑memory store (contexts, conversations, dedup set, active concurrency trackers)  
3. ├── LLM Client (multi‑provider, temperature=0, 25s timeout)  
4. ├── Composer  
5. │   ├── System prompt (rubric, anti‑patterns, few‑shot)  
6. │   ├── User prompt builder (4 contexts \+ pre‑computed peer gap)  
7. │   ├── Trigger‑kind dispatch (framing instructions)  
8. │   └── Post‑LLM validator  
9. ├── Conversation engine  
10. │   ├── Auto‑reply detector (regex \+ repeat count)  
11. │   ├── Intent commit detector (keyword heuristics)  
12. │   ├── Phase state machine (OUTREACH→QUALIFYING→ACTION→CLOSING)  
13. │   └── Language switcher (per‑turn Devanagari ratio)  
14. ├── Template registry (per‑kind template name \+ deterministic param extraction)

└── Fallback composer (safe static messages)

**Storage**: all state in memory (dicts/sets). Sufficient for the 60‑minute test; no external DB.

---

## **2\. Endpoints**

| Endpoint | Status | Details |
| ----- | ----- | ----- |
| `GET /v1/healthz` | ✅ planned | Returns `{ status, uptime_seconds, contexts_loaded }` – counts from `contexts` dict. |
| `GET /v1/metadata` | ✅ planned | Static team/model info. |
| `POST /v1/context` | ✅ planned | Idempotent upsert by `(scope, context_id)`. `version` higher → replace; equal → ack; lower → `409 stale_version`. |
| `POST /v1/tick` | ⚠️ core logic needs fixes | Decides which merchants to message; respects active convos, unanswered limits, expiration, priority. |
| `POST /v1/reply` | ⚠️ needs conv\_meta & phase | Handles multi‑turn flow, auto‑reply, intent commits, graceful exit. |
| `POST /v1/teardown` | ❌ missing | Clears all in‑memory state. Must accept and return `{ status: "ok" }`. |

### **2.1 `/v1/context` – subtle rule**

* Same version → **200** `accepted: true` (not conflict).  
* Lower version → **409** `stale_version`.  
* Higher version → **200** `accepted: true`, replace payload.

### **2.2 `/v1/tick` – corrected flow**

text

15. 1\. Parse available\_triggers.  
16. 2\. For each relevant trigger:  
17.    a. Skip if expired (expires\_at \< now).  
18.    b. Skip if global suppression key (scoped per merchant) already fired.  
19.    c. Resolve merchant, category, optional customer from context store.  
20.    d. Skip if merchant already has active conversation (merchant\_active\_conv not None).  
21.    e. Skip if merchant\_unanswered count \>= 3\.  
22.    f. Calculate priority \= urgency × engagement\_multiplier (1.5 if merchant replied in last 7d, else 1.0).  
23.    g. Add to candidates.  
24. 3\. Sort candidates by priority descending.  
25. 4\. Cap at 20 actions total, and at most \*\*1 per merchant\*\*.  
26. 5\. For each candidate:  
27.    a. Build user prompt (peer‑gap pre‑computed, owner first‑name, etc.).  
28.    b. Call LLM → validate output.  
29.    c. Generate conv\_id, store ConvMeta, set merchant\_active\_conv, add suppression key.  
30.    d. Append action (with template\_name \+ template\_params for first touch).

6\. Return { actions: \[...\] }.

### **2.3 `/v1/reply` – corrected flow**

text

31. 1\. Load ConvMeta → if missing, end conversation.  
32. 2\. Re‑hydrate full contexts (category, merchant, trigger, customer).  
33. 3\. Detect message type (order matters):  
34.    a. Hard no? → end, clear active conv.  
35.    b. Auto‑reply? → track count: 1st – low‑friction reply; 2nd – wait 24h; 3rd – end.  
36.    c. Intent commit? → set phase=ACTION, compose action message (no more qualifying).  
37.    d. Off‑topic? → polite redirect (use LLM one‑shot classification if needed).  
38.    e. Else → normal engaged reply, advance phase.  
39. 4\. Reset merchant\_unanswered.  
40. 5\. Validate output, return { action, body, cta, rationale }.  
41.    \- On "end", clear active conv.

   \- If action="wait", store wait\_until in conv\_meta.  
---

## **3\. State Management (critical data structures)**

python

42. contexts: dict\[tuple\[str,str\], dict\]   \# (scope, context\_id) \-\> {"version": int, "payload": dict}  
43. conv\_meta: dict\[str, ConvMeta\]         \# conv\_id \-\> ConvMeta  
44. conv\_turns: dict\[str, list\]            \# conv\_id \-\> \[{"role","msg","ts"}\]  
45.   
46. merchant\_active\_conv: dict\[str, str|None\]  \# merchant\_id \-\> active conv\_id (or None)  
47. merchant\_unanswered: dict\[str, int\]        \# consecutive unanswered sends per merchant  
48. 

suppression\_fired: set\[str\]            \# "{suppression\_key}:{merchant\_id}" keys already used

**ConvMeta** must include: `conv_id`, `merchant_id`, `trigger_id`, `customer_id`, `category_slug`, `phase`, `turns_sent`, `last_bot_body`, `initiated_at`, `auto_reply_count`, `wait_until`.

On `/v1/tick`, populate ConvMeta **before** returning the action.  
On `/v1/reply`, load ConvMeta, update fields, and persist.

---

## **4\. Composer – Prompt Engineering**

### **4.1 System Prompt (static)**

Already well‑conceived in plan. Must include:

* Role (Vera, colleague tone, no re‑introductions).  
* The 5‑dimension scoring rubric with explicit examples.  
* Anti‑patterns (generic offers, multiple CTAs, long preambles, hallucination, repetition).  
* CTA rules per trigger type.  
* URL rule: “include only when it adds value (research source, official notice); never for sales.”  
* **Few‑shot example** (the Dr. Meera research‑digest message from the brief) – this is the highest‑leverage addition.

### **4.2 User Prompt Builder**

Dynamic serialisation, with these **mandatory blocks** (ordered for LLM attention):

1. **WHY NOW – TRIGGER** (kind, urgency, framing instruction, payload).  
2. **THIS MERCHANT** (name, owner\_first\_name, locality, language, subscription, performance, 7‑day deltas).  
3. **PEER COMPARISON** (pre‑computed, e.g., “CTR 2.1% vs peer 3.0% – 30% BELOW peer median”).  
4. **ACTIVE OFFERS & SIGNALS**.  
5. **CUSTOMER AGGREGATE** (if applicable).  
6. **CONVERSATION HISTORY** (last 3 turns from conv\_meta).  
7. **CATEGORY VOICE** (tone, vocab, taboos).  
8. **RELEVANT DIGEST ITEM** (selected by `trigger.payload.top_item_id`, not all).  
9. **CUSTOMER** (if customer‑scoped trigger).  
10. **CONVERSATION STATE** (phase, turns\_sent, last\_bot\_body – DO NOT REPEAT).

#### **Peer Gap Computation**

python

49. def compute\_peer\_gap(merchant, peer):  
50.     ctr\_gap \= (merchant\['performance'\]\['ctr'\] \- peer\['avg\_ctr'\]) / peer\['avg\_ctr'\]  
51.     direction \= "ABOVE" if ctr\_gap \> 0 else "BELOW"

    return f"CTR {merchant\['performance'\]\['ctr'\]:.1%} vs peer {peer\['avg\_ctr'\]:.1%} — {abs(ctr\_gap):.0%} {direction} peer median"

Also add rating/review comparisons if available.

#### **Owner First‑Name**

python

52. def extract\_first\_name(identity\_name):  
53.     \# Remove honorifics, split, take first token.  
54.     for prefix in \["Dr.", "MD.", "Mr.", "Mrs.", "Ms."\]:  
55.         identity\_name \= identity\_name.replace(prefix, "").strip()  
56.     parts \= identity\_name.split()

    return parts\[0\] if parts else identity\_name

### **4.3 Trigger‑Kind Framing Instructions**

Inserted into the “WHY NOW” block. Full table as in your `final-approach_claude.md` §7.3, including `research_digest`, `perf_dip`, `recall_due`, `curious_ask_due`, etc. Each entry tells the LLM which compulsion lever to prioritise and the exact CTA style.

### **4.4 Social Proof & “Ask the Merchant” Levers**

* **Social proof**: the pre‑computed peer gap is the anchor. For `perf_dip`/`perf_spike`, the prompt explicitly says “use the peer comparison to create social proof.”  
* **Ask the merchant**: for `curious_ask_due` and optionally for `milestone_reached`, `perf_spike`, the framing instruction ends with “Ask the merchant a genuine, low‑stakes question about their business.”

---

## **5\. Multi‑Turn Conversation Logic**

### **5.1 Auto‑Reply Detection**

Pattern list (regex):

* “Thank you for contacting”, “Aapki jaankari ke liye”, “automated assistant”, “team tak pahuncha”, etc.  
* Track consecutive count in `ConvMeta.auto_reply_count`.  
* 1st detection → reply with a low‑friction hook (“Reply YES to talk to a real assistant”).  
* 2nd → `action: wait, wait_seconds: 86400`.  
* 3rd → `action: end`.

### **5.2 Intent Commit Detection**

Keyword list (case‑insensitive, Unicode‑aware):  
`"let's do it"`, `"go ahead"`, `"yes"`, `"haan"`, `"kar do"`, `"start"`, `"chalu karo"`, `"I want to join"`.  
When detected: immediately set `phase = ACTION`, skip any qualifying/pitch prompts, and craft an action‑oriented message (e.g., “Great\! Main abhi aapki profile update karti hoon…”).

### **5.3 Phase State Machine**

text  
OUTREACH → QUALIFYING → ACTION → CLOSING

* **OUTREACH**: first message; strong hook, single CTA.  
* **QUALIFYING**: merchant replied; answer questions, ask one follow‑up.  
* **ACTION**: commitment detected; execute the task, report progress.  
* **CLOSING**: wrap up, summarise value, set next step.

Transitions managed in `/v1/reply`:

* `OUTREACH` → `QUALIFYING` on any real reply.  
* `QUALIFYING` → `ACTION` on intent commit.  
* `ACTION` → `CLOSING` after 1–2 execution turns or if merchant gives thanks.  
* `CLOSING` → end.

Phase‑specific instructions injected in the user prompt (e.g., “Current phase: OUTREACH – use a strong curiosity hook and a single binary CTA”).

### **5.4 Hard‑No Detection**

Phrases: `"not interested"`, `"band karo"`, `"stop"`, `"unsubscribe"`. → immediate `action: end`.

### **5.5 Off‑Topic Handling**

Use a fast keyword check first; if uncertain, call LLM with a yes/no prompt: “Is this message asking about something completely unrelated to Vera’s mission? Answer only YES or NO.” If YES → polite redirect.

### **5.6 Per‑Turn Language Switching**

If last merchant message contains \>30% Devanagari characters → append to user prompt “Merchant’s last message was predominantly Hindi – use hi‑en mix.”

---

## **6\. Post‑LLM Validation**

python

57. def validate(output: dict, conv\_meta: ConvMeta) \-\> dict:  
58.     \# 1\. JSON parse – retry once.  
59.     \# 2\. body non‑empty.  
60.     \# 3\. cta in {"binary\_yes\_no","open\_ended","none","multi\_choice\_slot"} – defaulting.  
61.     \# 4\. body \!= conv\_meta.last\_bot\_body – if same, re‑prompt “do not repeat”.  
62.     \# 5\. Check taboos (category.taboos) – if found, re‑generate.  
63.     \# 6\. Hallucination check: any number/name not in contexts → re‑prompt.  
64.     \# 7\. URL policy: permit only if trigger.kind in {research\_digest, regulation\_change, compliance}.

    return output  
---

## **7\. Template Registry & Parameter Filling**

First message in a conversation must include `template_name` and `template_params` (WhatsApp template).  
**Do not rely on the LLM to extract parameters** – compute them deterministically from context.

Define per‑kind mapping:

python

65. TEMPLATES \= {  
66.     "research\_digest":      ("vera\_research\_digest\_v1",   \["owner\_name", "source", "key\_stat"\]),  
67.     "regulation\_change":    ("vera\_compliance\_alert\_v1",  \["owner\_name", "regulation", "deadline"\]),  
68.     "perf\_dip":             ("vera\_perf\_concern\_v1",      \["owner\_name", "metric", "peer\_comparison"\]),  
69.     "perf\_spike":           ("vera\_milestone\_v1",         \["owner\_name", "metric", "value"\]),  
70.     "renewal\_due":          ("vera\_renewal\_alert\_v1",     \["owner\_name", "days\_remaining", "plan"\]),  
71.     "festival\_upcoming":    ("vera\_festival\_v1",          \["owner\_name", "festival", "date"\]),  
72.     "curious\_ask\_due":      ("vera\_curiosity\_v1",         \["owner\_name", "question"\]),  
73.     "recall\_due":           ("merchant\_recall\_v1",        \["patient\_name", "months\_since", "slot\_options"\]),  
74.     "customer\_lapsed\_soft": ("merchant\_winback\_v1",       \["patient\_name", "offer", "slot"\]),  
75.     "appointment\_tomorrow": ("merchant\_appt\_confirm\_v1",  \["patient\_name", "date", "time"\]),  
76.     "\_default":             ("vera\_generic\_v1",           \["owner\_name", "topic"\]),

}

**Filler functions** compute params:

* `owner_name`: `extract_first_name(merchant.identity.name)`  
* `source`: `digest_item.title` or `"JIDA Oct 2026"`  
* `key_stat`: `digest_item.summary` or a pre‑digested stat.  
* `metric`: `"views"`, `"calls"` with delta.  
* `peer_comparison`: the pre‑computed peer gap string.  
* `days_remaining`, `plan`: from subscription.  
* `patient_name`, `months_since`, `slot_options`: from customer \+ merchant offers.

All params filled **before** appending to the tick response.

---

## **8\. Suppression & Dedup**

* Global set `suppression_fired` stores keys of the form `"{suppression_key}:{merchant_id}"`.  
* At tick, before processing a trigger, check if it’s in the set → skip.  
* After successful send, add the key.

---

## **9\. Fallback Composer**

When LLM fails (timeout, invalid JSON, empty body after retry), use a deterministic, template‑driven fallback:

python

77. def fallback\_compose(merchant, trigger, category):  
78.     name \= extract\_first\_name(merchant\['identity'\]\['name'\])  
79.     if trigger\['kind'\] \== 'renewal\_due':  
80.         days \= merchant\['subscription'\]\['days\_remaining'\]  
81.         return f"{name}, aapka Pro plan {days} din mein expire ho raha hai. Renew karen to features active rahenge. Reply YES to renew."  
82.     if trigger\['kind'\] \== 'perf\_dip':  
83.         metric \= trigger\['payload'\].get('metric', 'performance')  
84.         return f"{name}, aapke {metric} mein is hafte thodi girawat aayi hai. Main details pull kar sakti hoon — dekhen? Reply YES."  
85.     \# … other kinds …

    return f"{name}, Vera here — kuch useful update hai aapke account ke baare mein. Reply karo to jaano?"

Ensure language matching using `merchant.identity.languages`.

---

## **10\. Scoring Strategy – Maximising the Rubric**

| Dimension | Tactics |
| ----- | ----- |
| **Specificity** | Pre‑computed peer gap, exact performance deltas, digest source citations, actual slot times. |
| **Category Fit** | Voice injection, taboos enforced in validation, prompt explicitly says “use peer/clinical tone for dentists”. |
| **Merchant Fit** | Owner first‑name, language preference, personalised signals (stale\_posts, below peer), reference to their own offers. |
| **Trigger Relevance** | First/second sentence explicitly names the trigger reason (e.g., “JIDA’s Oct issue landed”, “Your calls dropped 22% this week”). |
| **Engagement Compulsion** | Social proof (peer gap), asking the merchant (curiosity), effort externalisation (“I’ve drafted it—just say go”). Always single binary CTA in last sentence. |

---

## **11\. Implementation Checklist**

| Component | Status | Notes |
| ----- | ----- | ----- |
| FastAPI skeleton (5 endpoints) | ✅ planned | All routes defined, basic logic stubbed. |
| LLM client abstraction | ✅ planned | Multi‑provider, temperature=0, timeout 25s. |
| `POST /v1/context` idempotent | ✅ planned | Version comparison, replace logic. |
| `POST /v1/teardown` | ❌ missing | Implement clear of all dicts. |
| `ConvMeta` data structure | ❌ missing | Define and populate at tick/reply. |
| `merchant_active_conv` tracking | ❌ missing | Gate in tick, clear on end. |
| `merchant_unanswered` tracking | ❌ missing | Increment on send, reset on real reply, gate at 3\. |
| Expired trigger skip | ❌ missing | Check `expires_at` against `now`. |
| Priority scoring with engagement multiplier | ❌ missing | Compute during tick candidate selection. |
| Per‑merchant rate limit (max 1/tick) | ❌ missing | Enforce in candidate loop. |
| Peer gap pre‑computation | ❌ missing | `compute_peer_gap` function, injected into user prompt. |
| Few‑shot example in system prompt | ❌ missing | Copy the Dr. Meera example verbatim. |
| Trigger‑kind dispatch with framing table | ✅ planned | Exists in plan, ensure all 15+ kinds covered. |
| Owner first‑name extraction | ❌ missing | `extract_first_name()` sanitisation function. |
| Per‑turn language detection | ❌ missing | Devanagari ratio \+ prompt adjustment. |
| Template registry & deterministic param filling | ❌ missing | Map trigger kind to templates/filler functions. |
| Suppression key scoped per merchant | ⚠️ needs fix | Global set key format `"key:merchant_id"`. |
| Post‑LLM validation (taboo, repetition, hallucination, URL policy) | ⚠️ partially | Steps defined, need full implementation. |
| Auto‑reply detection (regex \+ repeat counter) | ✅ planned | Patterns in code, logic in reply handler. |
| Intent commit detection | ✅ planned | Heuristic list; ensure Hindi phrases included. |
| Phase state machine (OUTREACH→ …) | ❌ missing | Define transitions, inject phase in prompt. |
| Off‑topic handling (LLM fallback) | ❌ missing | Simple classification prompt. |
| Wait/resume logic | ❌ missing | Store `wait_until`, skip in tick if still active. |
| Fallback composer | ⚠️ partially | Plan has concept, add more kinds and language awareness. |

---

## **12\. Testing & Self‑Assessment**

* Run the provided `judge_simulator.py` locally, observe scores.  
* Simulate auto‑reply hell (send same canned text 4×), verify exit after 3\.  
* Simulate intent transition (“ok let’s do it”) – check that phase switches to ACTION.  
* Verify that a merchant with 3 unanswered sends is skipped in subsequent ticks.  
* Confirm `POST /v1/teardown` clears state.  
* Ensure no duplicate suppression keys are fired.

---

## **13\. Deployment**

* Use `uvicorn bot:app --host 0.0.0.0 --port 8080`.  
* Expose via ngrok or cloud VM.  
* Set environment variables: `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`.  
* Ensure 30‑second tick/reply timeout; implement early return with empty actions if LLM call might exceed budget.

---

This final approach folds in all the improvements from `final-approach_claude.md` and addresses the remaining gaps (template‑param separation, teardown, detailed detection rules, phase‑state transitions, off‑topic handling). Follow the checklist to turn the design into a competition‑winning bot.

CAN YOU PLEASE RETURN A .md file with all of this

We need to produce a final Markdown file as requested. The user is asking for a `.md` file that consolidates everything. In the conversation, the assistant has already provided a long answer that includes a "Final Approach: Vera AI Bot (final-approach.md)" section. The user now says "CAN YOU PLEASE RETURN A .md file with all of this". They likely want the entire response as a downloadable file. The assistant can't literally return a file, but it can output the content in a code block or as a raw text that they can copy and save. I'll give them the markdown content inside a code fence with a filename suggestion. I'll make sure it's the complete final approach document as described in the answer, which already is an extensive markdown. I'll just output it clearly.

Below is the complete `final-approach.md` file content. Copy it and save it as a `.md` file.

markdown

86. \# Final Approach: Vera AI Bot  
87.   
88. \*\*Last updated\*\*: 2026-05-02    
89. \*\*Status\*\*: Authoritative — top-to-bottom solution design with implementation status flags.    
90. \*\*Legend\*\*: ✅ Already planned/implemented | ⚠️ Partially done / needs fix | ❌ Missing entirely  
91.   
92. \---  
93.   
94. \#\# 1\. Architecture Overview

FastAPI HTTP Server (bot.py)  
├── In‑memory store (contexts, conversations, dedup set, active concurrency trackers)  
├── LLM Client (multi‑provider, temperature=0, 25s timeout)  
├── Composer  
│ ├── System prompt (rubric, anti‑patterns, few‑shot)  
│ ├── User prompt builder (4 contexts \+ pre‑computed peer gap)  
│ ├── Trigger‑kind dispatch (framing instructions)  
│ └── Post‑LLM validator  
├── Conversation engine  
│ ├── Auto‑reply detector (regex \+ repeat count)  
│ ├── Intent commit detector (keyword heuristics)  
│ ├── Phase state machine (OUTREACH→QUALIFYING→ACTION→CLOSING)  
│ └── Language switcher (per‑turn Devanagari ratio)  
├── Template registry (per‑kind template name \+ deterministic param extraction)  
└── Fallback composer (safe static messages)

text

95.   
96. \*\*Storage\*\*: all state in memory (dicts/sets). Sufficient for the 60‑minute test; no external DB.  
97.   
98. \---  
99.   
100. \#\# 2\. Endpoints  
101.   
102. | Endpoint | Status | Details |  
103. |----------|--------|---------|  
104. | \`GET /v1/healthz\` | ✅ planned | Returns \`{ status, uptime\_seconds, contexts\_loaded }\` – counts from \`contexts\` dict. |  
105. | \`GET /v1/metadata\` | ✅ planned | Static team/model info. |  
106. | \`POST /v1/context\` | ✅ planned | Idempotent upsert by \`(scope, context\_id)\`. \`version\` higher → replace; equal → ack; lower → \`409 stale\_version\`. |  
107. | \`POST /v1/tick\` | ⚠️ core logic needs fixes | Decides which merchants to message; respects active convos, unanswered limits, expiration, priority. |  
108. | \`POST /v1/reply\` | ⚠️ needs conv\_meta & phase | Handles multi‑turn flow, auto‑reply, intent commits, graceful exit. |  
109. | \`POST /v1/teardown\` | ❌ missing | Clears all in‑memory state. Must accept and return \`{ status: "ok" }\`. |  
110.   
111. \#\#\# 2.1 \`/v1/context\` – subtle rule  
112. \- Same version → \*\*200\*\* \`accepted: true\` (not conflict).  
113. \- Lower version → \*\*409\*\* \`stale\_version\`.  
114. \- Higher version → \*\*200\*\* \`accepted: true\`, replace payload.  
115. 

\#\#\# 2.2 \`/v1/tick\` – corrected flow

1. Parse available\_triggers.  
2. For each relevant trigger:  
   a. Skip if expired (expires\_at \< now).  
   b. Skip if global suppression key (scoped per merchant) already fired.  
   c. Resolve merchant, category, optional customer from context store.  
   d. Skip if merchant already has active conversation (merchant\_active\_conv not None).  
   e. Skip if merchant\_unanswered count \>= 3\.  
   f. Calculate priority \= urgency × engagement\_multiplier (1.5 if merchant replied in last 7d, else 1.0).  
   g. Add to candidates.  
3. Sort candidates by priority descending.  
4. Cap at 20 actions total, and at most **1 per merchant**.  
5. For each candidate:  
   a. Build user prompt (peer‑gap pre‑computed, owner first‑name, etc.).  
   b. Call LLM → validate output.  
   c. Generate conv\_id, store ConvMeta, set merchant\_active\_conv, add suppression key.  
   d. Append action (with template\_name \+ template\_params for first touch).  
6. Return { actions: \[...\] }.

text

116. 

\#\#\# 2.3 \`/v1/reply\` – corrected flow

1. Load ConvMeta → if missing, end conversation.  
2. Re‑hydrate full contexts (category, merchant, trigger, customer).  
3. Detect message type (order matters):  
   a. Hard no? → end, clear active conv.  
   b. Auto‑reply? → track count: 1st – low‑friction reply; 2nd – wait 24h; 3rd – end.  
   c. Intent commit? → set phase=ACTION, compose action message (no more qualifying).  
   d. Off‑topic? → polite redirect (use LLM one‑shot classification if needed).  
   e. Else → normal engaged reply, advance phase.  
4. Reset merchant\_unanswered.  
5. Validate output, return { action, body, cta, rationale }.  
   * On "end", clear active conv.  
   * If action="wait", store wait\_until in conv\_meta.

text

117.   
118. \---  
119.   
120. \#\# 3\. State Management (critical data structures)  
121.   
122. \`\`\`python  
123. contexts: dict\[tuple\[str,str\], dict\]   \# (scope, context\_id) \-\> {"version": int, "payload": dict}  
124. conv\_meta: dict\[str, ConvMeta\]         \# conv\_id \-\> ConvMeta  
125. conv\_turns: dict\[str, list\]            \# conv\_id \-\> \[{"role","msg","ts"}\]  
126.   
127. merchant\_active\_conv: dict\[str, str|None\]  \# merchant\_id \-\> active conv\_id (or None)  
128. merchant\_unanswered: dict\[str, int\]        \# consecutive unanswered sends per merchant  
129. 

suppression\_fired: set\[str\]            \# "{suppression\_key}:{merchant\_id}" keys already used

**ConvMeta** must include: `conv_id`, `merchant_id`, `trigger_id`, `customer_id`, `category_slug`, `phase`, `turns_sent`, `last_bot_body`, `initiated_at`, `auto_reply_count`, `wait_until`.

On `/v1/tick`, populate ConvMeta **before** returning the action.  
On `/v1/reply`, load ConvMeta, update fields, and persist.

---

## **4\. Composer – Prompt Engineering**

### **4.1 System Prompt (static)**

Already well‑conceived in plan. Must include:

* Role (Vera, colleague tone, no re‑introductions).  
* The 5‑dimension scoring rubric with explicit examples.  
* Anti‑patterns (generic offers, multiple CTAs, long preambles, hallucination, repetition).  
* CTA rules per trigger type.  
* URL rule: “include only when it adds value (research source, official notice); never for sales.”  
* **Few‑shot example** (the Dr. Meera research‑digest message from the brief) – this is the highest‑leverage addition.

### **4.2 User Prompt Builder**

Dynamic serialisation, with these **mandatory blocks** (ordered for LLM attention):

1. **WHY NOW – TRIGGER** (kind, urgency, framing instruction, payload).  
2. **THIS MERCHANT** (name, owner\_first\_name, locality, language, subscription, performance, 7‑day deltas).  
3. **PEER COMPARISON** (pre‑computed, e.g., “CTR 2.1% vs peer 3.0% – 30% BELOW peer median”).  
4. **ACTIVE OFFERS & SIGNALS**.  
5. **CUSTOMER AGGREGATE** (if applicable).  
6. **CONVERSATION HISTORY** (last 3 turns from conv\_meta).  
7. **CATEGORY VOICE** (tone, vocab, taboos).  
8. **RELEVANT DIGEST ITEM** (selected by `trigger.payload.top_item_id`, not all).  
9. **CUSTOMER** (if customer‑scoped trigger).  
10. **CONVERSATION STATE** (phase, turns\_sent, last\_bot\_body – DO NOT REPEAT).

#### **Peer Gap Computation**

python

130. def compute\_peer\_gap(merchant, peer):  
131.     ctr\_gap \= (merchant\['performance'\]\['ctr'\] \- peer\['avg\_ctr'\]) / peer\['avg\_ctr'\]  
132.     direction \= "ABOVE" if ctr\_gap \> 0 else "BELOW"

    return f"CTR {merchant\['performance'\]\['ctr'\]:.1%} vs peer {peer\['avg\_ctr'\]:.1%} — {abs(ctr\_gap):.0%} {direction} peer median"

Also add rating/review comparisons if available.

#### **Owner First‑Name**

python

133. def extract\_first\_name(identity\_name):  
134.     \# Remove honorifics, split, take first token.  
135.     for prefix in \["Dr.", "MD.", "Mr.", "Mrs.", "Ms."\]:  
136.         identity\_name \= identity\_name.replace(prefix, "").strip()  
137.     parts \= identity\_name.split()

    return parts\[0\] if parts else identity\_name

### **4.3 Trigger‑Kind Framing Instructions**

Inserted into the “WHY NOW” block. Full table as follows (each entry tells the LLM which compulsion lever and CTA style):

| Trigger Kind | Framing Instruction |
| ----- | ----- |
| `research_digest` | "Share this as a peer knowledge update. Cite the source. Frame as 'worth a look.' Offer to pull the abstract or draft a patient-ed message. Use curiosity lever." |
| `regulation_change` / `compliance` | "Flag urgency. Name the regulation and deadline explicitly. Offer concrete next steps. Use loss aversion." |
| `recall_due` | "Gentle recall — name the patient, time since last visit, real slots with dates and times, real price. Honor language preference. CTA: multi\_choice\_slot." |
| `perf_dip` | "Name the specific metric that dropped and by how much vs peer. Frame as concern, offer one actionable fix. Use loss aversion." |
| `perf_spike` | "Celebrate with a specific number. Ask what's working. Suggest leveraging it. Use reciprocity (I noticed this for you)." |
| `renewal_due` | "Loss aversion: name exactly what they lose and when. Days remaining. Binary YES/STOP." |
| `festival_upcoming` | "Name the festival and date. Category-specific opportunity. Offer a specific content piece or campaign draft. Ask for YES/STOP." |
| `curious_ask_due` | "Ask the merchant one specific, low-stakes question about their practice. Use lever \#7 (asking the merchant)." |
| `milestone_reached` | "Celebrate with the specific milestone number. Ask what they'd like to leverage next. Use social proof (you're now ahead of X% of peers)." |
| `dormant_with_vera` | "Re-engage with a curiosity hook or a value-add. Don't mention the dormancy period. Use reciprocity." |
| `competitor_opened` | "Voyeur hook: name distance and category. Offer to help differentiate. Use specificity \+ curiosity." |
| `review_theme_emerged` | "Quote the pattern (not individual review). Name the opportunity/risk it signals. Offer a concrete next step." |
| `appointment_tomorrow` | "Confirmation message: patient name, date, time, what's happening. Easy reschedule CTA." |
| `customer_lapsed_soft` | "Warm, no-judgment winback. Name time since last visit. Specific offer \+ slot. Language match. binary\_yes\_no." |
| `customer_lapsed_hard` | "Softer than lapsed\_soft. Acknowledge the gap. Lead with value (new offer, new service). Ask a question rather than a hard CTA." |
| `chronic_refill_due` | "Precise: molecule names, dosage, total savings, delivery option. Clinical – no hype." |

### **4.4 Social Proof & “Ask the Merchant” Levers**

* **Social proof**: the pre‑computed peer gap is the anchor. For `perf_dip`/`perf_spike`, the prompt explicitly says “use the peer comparison to create social proof.”  
* **Ask the merchant**: for `curious_ask_due` and optionally for `milestone_reached`, `perf_spike`, the framing instruction ends with “Ask the merchant a genuine, low‑stakes question about their business.”

---

## **5\. Multi‑Turn Conversation Logic**

### **5.1 Auto‑Reply Detection**

Pattern list (regex):

* “Thank you for contacting”, “Aapki jaankari ke liye”, “automated assistant”, “team tak pahuncha”, etc.  
* Track consecutive count in `ConvMeta.auto_reply_count`.  
* 1st detection → reply with a low‑friction hook (“Reply YES to talk to a real assistant”).  
* 2nd → `action: wait, wait_seconds: 86400`.  
* 3rd → `action: end`.

### **5.2 Intent Commit Detection**

Keyword list (case‑insensitive, Unicode‑aware):  
`"let's do it"`, `"go ahead"`, `"yes"`, `"haan"`, `"kar do"`, `"start"`, `"chalu karo"`, `"I want to join"`.  
When detected: immediately set `phase = ACTION`, skip any qualifying/pitch prompts, and craft an action‑oriented message (e.g., “Great\! Main abhi aapki profile update karti hoon…”).

### **5.3 Phase State Machine**

text  
OUTREACH → QUALIFYING → ACTION → CLOSING

* **OUTREACH**: first message; strong hook, single CTA.  
* **QUALIFYING**: merchant replied; answer questions, ask one follow‑up.  
* **ACTION**: commitment detected; execute the task, report progress.  
* **CLOSING**: wrap up, summarise value, set next step.

Transitions managed in `/v1/reply`:

* `OUTREACH` → `QUALIFYING` on any real reply.  
* `QUALIFYING` → `ACTION` on intent commit.  
* `ACTION` → `CLOSING` after 1–2 execution turns or if merchant gives thanks.  
* `CLOSING` → end.

Phase‑specific instructions injected in the user prompt (e.g., “Current phase: OUTREACH – use a strong curiosity hook and a single binary CTA”).

### **5.4 Hard‑No Detection**

Phrases: `"not interested"`, `"band karo"`, `"stop"`, `"unsubscribe"`. → immediate `action: end`.

### **5.5 Off‑Topic Handling**

Use a fast keyword check first; if uncertain, call LLM with a yes/no prompt: “Is this message asking about something completely unrelated to Vera’s mission? Answer only YES or NO.” If YES → polite redirect.

### **5.6 Per‑Turn Language Switching**

If last merchant message contains \>30% Devanagari characters → append to user prompt “Merchant’s last message was predominantly Hindi – use hi‑en mix.”

---

## **6\. Post‑LLM Validation**

python

138. def validate(output: dict, conv\_meta: ConvMeta) \-\> dict:  
139.     \# 1\. JSON parse – retry once.  
140.     \# 2\. body non‑empty.  
141.     \# 3\. cta in {"binary\_yes\_no","open\_ended","none","multi\_choice\_slot"} – defaulting.  
142.     \# 4\. body \!= conv\_meta.last\_bot\_body – if same, re‑prompt “do not repeat”.  
143.     \# 5\. Check taboos (category.taboos) – if found, re‑generate.  
144.     \# 6\. Hallucination check: any number/name not in contexts → re‑prompt.  
145.     \# 7\. URL policy: permit only if trigger.kind in {research\_digest, regulation\_change, compliance}.

    return output  
---

## **7\. Template Registry & Parameter Filling**

First message in a conversation must include `template_name` and `template_params` (WhatsApp template).  
**Do not rely on the LLM to extract parameters** – compute them deterministically from context.

Define per‑kind mapping:

python

146. TEMPLATES \= {  
147.     "research\_digest":      ("vera\_research\_digest\_v1",   \["owner\_name", "source", "key\_stat"\]),  
148.     "regulation\_change":    ("vera\_compliance\_alert\_v1",  \["owner\_name", "regulation", "deadline"\]),  
149.     "perf\_dip":             ("vera\_perf\_concern\_v1",      \["owner\_name", "metric", "peer\_comparison"\]),  
150.     "perf\_spike":           ("vera\_milestone\_v1",         \["owner\_name", "metric", "value"\]),  
151.     "renewal\_due":          ("vera\_renewal\_alert\_v1",     \["owner\_name", "days\_remaining", "plan"\]),  
152.     "festival\_upcoming":    ("vera\_festival\_v1",          \["owner\_name", "festival", "date"\]),  
153.     "curious\_ask\_due":      ("vera\_curiosity\_v1",         \["owner\_name", "question"\]),  
154.     "recall\_due":           ("merchant\_recall\_v1",        \["patient\_name", "months\_since", "slot\_options"\]),  
155.     "customer\_lapsed\_soft": ("merchant\_winback\_v1",       \["patient\_name", "offer", "slot"\]),  
156.     "appointment\_tomorrow": ("merchant\_appt\_confirm\_v1",  \["patient\_name", "date", "time"\]),  
157.     "\_default":             ("vera\_generic\_v1",           \["owner\_name", "topic"\]),

}

**Filler functions** compute params:

* `owner_name`: `extract_first_name(merchant.identity.name)`  
* `source`: `digest_item.title` or `"JIDA Oct 2026"`  
* `key_stat`: `digest_item.summary` or a pre‑digested stat.  
* `metric`: `"views"`, `"calls"` with delta.  
* `peer_comparison`: the pre‑computed peer gap string.  
* `days_remaining`, `plan`: from subscription.  
* `patient_name`, `months_since`, `slot_options`: from customer \+ merchant offers.

All params filled **before** appending to the tick response.

---

## **8\. Suppression & Dedup**

* Global set `suppression_fired` stores keys of the form `"{suppression_key}:{merchant_id}"`.  
* At tick, before processing a trigger, check if it’s in the set → skip.  
* After successful send, add the key.

---

## **9\. Fallback Composer**

When LLM fails (timeout, invalid JSON, empty body after retry), use a deterministic, template‑driven fallback:

python

158. def fallback\_compose(merchant, trigger, category):  
159.     name \= extract\_first\_name(merchant\['identity'\]\['name'\])  
160.     if trigger\['kind'\] \== 'renewal\_due':  
161.         days \= merchant\['subscription'\]\['days\_remaining'\]  
162.         return f"{name}, aapka Pro plan {days} din mein expire ho raha hai. Renew karen to features active rahenge. Reply YES to renew."  
163.     if trigger\['kind'\] \== 'perf\_dip':  
164.         metric \= trigger\['payload'\].get('metric', 'performance')  
165.         return f"{name}, aapke {metric} mein is hafte thodi girawat aayi hai. Main details pull kar sakti hoon — dekhen? Reply YES."  
166.     \# … other kinds …

    return f"{name}, Vera here — kuch useful update hai aapke account ke baare mein. Reply karo to jaano?"

Ensure language matching using `merchant.identity.languages`.

---

## **10\. Scoring Strategy – Maximising the Rubric**

| Dimension | Tactics |
| ----- | ----- |
| **Specificity** | Pre‑computed peer gap, exact performance deltas, digest source citations, actual slot times. |
| **Category Fit** | Voice injection, taboos enforced in validation, prompt explicitly says “use peer/clinical tone for dentists”. |
| **Merchant Fit** | Owner first‑name, language preference, personalised signals (stale\_posts, below peer), reference to their own offers. |
| **Trigger Relevance** | First/second sentence explicitly names the trigger reason (e.g., “JIDA’s Oct issue landed”, “Your calls dropped 22% this week”). |
| **Engagement Compulsion** | Social proof (peer gap), asking the merchant (curiosity), effort externalisation (“I’ve drafted it—just say go”). Always single binary CTA in last sentence. |

---

## **11\. Implementation Checklist**

| Component | Status | Notes |
| ----- | ----- | ----- |
| FastAPI skeleton (5 endpoints) | ✅ planned | All routes defined, basic logic stubbed. |
| LLM client abstraction | ✅ planned | Multi‑provider, temperature=0, timeout 25s. |
| `POST /v1/context` idempotent | ✅ planned | Version comparison, replace logic. |
| `POST /v1/teardown` | ❌ missing | Implement clear of all dicts. |
| `ConvMeta` data structure | ❌ missing | Define and populate at tick/reply. |
| `merchant_active_conv` tracking | ❌ missing | Gate in tick, clear on end. |
| `merchant_unanswered` tracking | ❌ missing | Increment on send, reset on real reply, gate at 3\. |
| Expired trigger skip | ❌ missing | Check `expires_at` against `now`. |
| Priority scoring with engagement multiplier | ❌ missing | Compute during tick candidate selection. |
| Per‑merchant rate limit (max 1/tick) | ❌ missing | Enforce in candidate loop. |
| Peer gap pre‑computation | ❌ missing | `compute_peer_gap` function, injected into user prompt. |
| Few‑shot example in system prompt | ❌ missing | Copy the Dr. Meera example verbatim. |
| Trigger‑kind dispatch with framing table | ✅ planned | Exists in plan, ensure all 15+ kinds covered. |
| Owner first‑name extraction | ❌ missing | `extract_first_name()` sanitisation function. |
| Per‑turn language detection | ❌ missing | Devanagari ratio \+ prompt adjustment. |
| Template registry & deterministic param filling | ❌ missing | Map trigger kind to templates/filler functions. |
| Suppression key scoped per merchant | ⚠️ needs fix | Global set key format `"key:merchant_id"`. |
| Post‑LLM validation (taboo, repetition, hallucination, URL policy) | ⚠️ partially | Steps defined, need full implementation. |
| Auto‑reply detection (regex \+ repeat counter) | ✅ planned | Patterns in code, logic in reply handler. |
| Intent commit detection | ✅ planned | Heuristic list; ensure Hindi phrases included. |
| Phase state machine (OUTREACH→ …) | ❌ missing | Define transitions, inject phase in prompt. |
| Off‑topic handling (LLM fallback) | ❌ missing | Simple classification prompt. |
| Wait/resume logic | ❌ missing | Store `wait_until`, skip in tick if still active. |
| Fallback composer | ⚠️ partially | Plan has concept, add more kinds and language awareness. |

---

## **12\. Testing & Self‑Assessment**

* Run the provided `judge_simulator.py` locally, observe scores.  
* Simulate auto‑reply hell (send same canned text 4×), verify exit after 3\.  
* Simulate intent transition (“ok let’s do it”) – check that phase switches to ACTION.  
* Verify that a merchant with 3 unanswered sends is skipped in subsequent ticks.  
* Confirm `POST /v1/teardown` clears state.  
* Ensure no duplicate suppression keys are fired.

---

## **13\. Deployment**

* Use `uvicorn bot:app --host 0.0.0.0 --port 8080`.  
* Expose via ngrok or cloud VM.  
* Set environment variables: `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`.  
* Ensure 30‑second tick/reply timeout; implement early return with empty actions if LLM call might exceed budget.

text

167. 

This is the complete final approach document. Save it as \`final-approach.md\` and use the checklist to track your implementation progress.

168. 