# Understanding — magicpin Vera AI Challenge

## Problem Summary
Build an AI bot (HTTP API) that composes WhatsApp messages for Indian merchants + their customers. Replicates and improves upon magicpin's "Vera" product. Same base dataset for all participants; LLM judge scores output.

## What the Bot Must Do
- Accept context pushes (category, merchant, customer, trigger) via HTTP
- On periodic ticks, decide whether to send proactive merchant/customer messages
- Handle multi-turn conversations (reply to simulated merchant/customer responses)
- Detect auto-replies, handle intent transitions, know when to exit

## Inputs (4-context framework)
| Context | What it provides |
|---|---|
| **CategoryContext** | Vertical-specific: voice rules, offer catalog, peer stats, research digest, seasonal beats, trend signals |
| **MerchantContext** | Per-business: identity, subscription, performance, offers, conversation history, customer aggregates, signals |
| **TriggerContext** | Why now: kind (research_digest, recall_due, perf_dip, festival, etc.), urgency 1-5, suppression key |
| **CustomerContext** (optional) | Per-customer: identity, relationship/visits, state, preferences, consent |

## Output Contract (5 HTTP endpoints)
| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/healthz` | GET | Liveness + context counts |
| `/v1/metadata` | GET | Team identity + approach |
| `/v1/context` | POST | Push/replace context; idempotent on (scope, context_id, version) |
| `/v1/tick` | POST | Periodic wake-up; return actions[] (0-20) or empty |
| `/v1/reply` | POST | Handle merchant/customer reply; return send/wait/end |

## Hard Constraints
- 30s timeout per call; 10 req/s max
- First outbound must use template (template_name + params)
- Single primary CTA per message (binary YES/STOP, open_ended, or none)
- No fabricated data — anchor on verifiable context facts
- No URLs in body (hard fail per api-call-examples.md F.4)
- Match merchant's language preference; hi-en code-mix OK
- Deterministic outputs (temp=0 for LLM calls)
- Body length appropriate for WhatsApp

## Evaluation Criteria (5 dimensions × 0-10 = 50 max)
1. **Specificity** — concrete numbers, dates, headlines, source citations
2. **Category fit** — voice, vocabulary, offer format matches vertical
3. **Merchant fit** — personalized to this specific merchant's state
4. **Trigger relevance** — clearly communicates "why now"
5. **Engagement compulsion** — curiosity, social proof, loss aversion, effort externalization, single-binary CTA

### Post-submission injections (+5 bonus per dimension)
- New digest items, updated performance, new triggers, customer contexts added mid-test

### Replay test (top 10 only, +30 max)
- Auto-reply detection, intent transition, hostile/off-topic handling

## Risks / Traps
- **Auto-reply pollution**: 40-70% of replies are canned; must detect same message 3+ times
- **Intent-handoff failure**: Merchant says "let's do it" → must switch from qualifying to action
- **Generic copy penalty**: "X% off" loses to "Haircut @ ₹99"
- **URL penalty**: -3 per URL in body
- **Repetition**: -2 per repeat of same body text in conversation
- **Timeout**: -1 per timeout; 3 consecutive healthz fails = disqualification
- **Malformed JSON**: -2 per malformed action
- **Hallucination**: citing data not in contexts = severe penalty
- **Language mismatch**: ignoring `identity.languages` loses points

## Dataset
- 5 categories (dentists, salons, restaurants, gyms, pharmacies)
- 50 merchants (10 per category)
- 200 customers
- 100 triggers (external + internal, merchant + customer scope)
- 30 canonical test pairs for submission

## Unknowns / Assumptions
- No real LLM key provided; solution must be model-agnostic with configurable provider
- Multi-turn via conversation_handlers.py is optional but tiebreaker
- judge_simulator.py provided for local testing