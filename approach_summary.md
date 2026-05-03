# Vera AI Bot Challenge - Solution Approach

## 1. Problem Summary
The challenge requires building an AI assistant ("Vera") for Indian local businesses on WhatsApp. The bot must ingest dynamic contexts (Category, Merchant, Trigger, and optionally Customer) and compose highly specific, actionable, and engaging messages. It must operate within strict constraints: deterministic output, specific CTAs, no URLs, no hallucinations, and intelligent multi-turn conversation handling (auto-reply detection, intent handoff).

## 2. System Architecture
The solution is built as a lightweight, fast **FastAPI HTTP Server** implementing the required 5-endpoint contract (`/v1/healthz`, `/v1/metadata`, `/v1/context`, `/v1/tick`, `/v1/reply`).

* **State Management:** Uses in-memory dictionaries to store contexts (`contexts`), track conversation histories (`conversations`), and prevent duplicate nudges (`used_suppression_keys`). 
* **LLM Client Abstraction:** A custom, dependency-free HTTP client (`LLMClient`) that supports multiple providers (OpenAI, Anthropic, Gemini, DeepSeek, Groq) using a unified interface. It enforces `temperature=0.0` for deterministic outputs and respects the 30s timeout budget.

## 3. Composition Strategy (Prompt-Dispatch)
Instead of a single monolithic prompt, the solution uses a **Trigger-Kind Prompt Dispatch** system:
* **Universal System Prompt:** Enforces the 5-dimension rubric (Specificity, Category Fit, Merchant Fit, Trigger Relevance, Engagement Compulsion), CTA constraints, and anti-patterns.
* **Dynamic User Prompt:** Serializes the specific contexts (Voice rules, Peer stats, Offers, Identity, Signals) into structured text.
* **Trigger Framing:** Maps `trigger.kind` to specific behavioral instructions (e.g., `research_digest` forces a peer-knowledge framing, while `perf_dip` forces a concern + actionable solution framing).

## 4. Multi-Turn & Edge Case Handling
The bot features robust pre- and post-processing to handle real-world WhatsApp behavior:
* **Auto-Reply Detection:** Uses regex patterns (e.g., "Thank you for contacting", "Aapki jaankari ke liye") combined with a repeat counter. 
    * *1st time:* Acknowledges the auto-reply and drops a low-friction "Reply Yes" hook.
    * *2nd time:* Backs off for 24 hours.
    * *3rd time:* Gracefully exits the conversation.
* **Intent Transition Detection:** Uses an `is_intent_commit` heuristic. If a merchant replies with a commitment phrase ("let's do it", "go ahead"), the bot instantly skips further qualification and transitions to action/execution mode.
* **Hard No Detection:** Recognizes opt-out phrases and ends the conversation gracefully.
* **Conversation State Machine:** An optional advanced handler (`conversation_handlers.py`) models the chat using distinct phases (`INITIAL_OUTREACH`, `QUALIFYING`, `ACTION_EXECUTING`) to control the flow across multiple turns.

## 5. Resilience and Safety
* **Post-LLM Validation:** The output is strictly parsed for JSON. Any hallucinated URLs are regex-stripped, and the CTA is validated against the allowed enum set.
* **Fallback Composer:** If the LLM times out, fails, or produces invalid output, a `_fallback_compose` function generates a safe, templated message based on the exact context state (e.g., calculating days left on a subscription or specific performance dips), ensuring the bot never fails a request.

## 6. Key Trade-offs
* **In-Memory Storage:** Chosen for low latency during the 60-minute test window, prioritizing speed over persistence.
* **No RAG:** The entire category digest and offer catalog are injected directly into the prompt. Given the challenge constraints, this guarantees maximum context awareness without the overhead of a vector database.