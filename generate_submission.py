#!/usr/bin/env python3
"""
Generate submission.jsonl from the expanded dataset and test_pairs.json.

Usage:
    # With LLM API key (produces best results):
    export LLM_PROVIDER=openai
    export LLM_API_KEY=sk-...
    export LLM_MODEL=gpt-4o
    python generate_submission.py

    # Without API key (uses fallback composer):
    python generate_submission.py

Output: submission.jsonl (30 lines, one per test pair)
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Add parent to path so we can import bot
sys.path.insert(0, str(Path(__file__).parent))

from bot import compose, contexts as bot_contexts, used_suppression_keys


def load_json(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    dataset_dir = Path(__file__).parent / "dataset" / "expanded"
    test_pairs = load_json(dataset_dir / "test_pairs.json")["pairs"]

    # Pre-load all contexts into the bot's in-memory store
    # (simulating what the judge does during warmup)

    # Load categories
    for cat_file in (dataset_dir / "categories").glob("*.json"):
        cat = load_json(cat_file)
        bot_contexts[("category", cat["slug"])] = {"version": 1, "payload": cat}

    # Load merchants
    merch_dir = dataset_dir / "merchants"
    if merch_dir.exists():
        for m_file in merch_dir.glob("*.json"):
            m = load_json(m_file)
            bot_contexts[("merchant", m["merchant_id"])] = {"version": 1, "payload": m}

    # Load customers
    cust_dir = dataset_dir / "customers"
    if cust_dir.exists():
        for c_file in cust_dir.glob("*.json"):
            c = load_json(c_file)
            bot_contexts[("customer", c["customer_id"])] = {"version": 1, "payload": c}

    # Load triggers
    trig_dir = dataset_dir / "triggers"
    if trig_dir.exists():
        for t_file in trig_dir.glob("*.json"):
            t = load_json(t_file)
            bot_contexts[("trigger", t["id"])] = {"version": 1, "payload": t}

    print(f"Loaded {sum(1 for k in bot_contexts if k[0]=='category')} categories, "
          f"{sum(1 for k in bot_contexts if k[0]=='merchant')} merchants, "
          f"{sum(1 for k in bot_contexts if k[0]=='customer')} customers, "
          f"{sum(1 for k in bot_contexts if k[0]=='trigger')} triggers")

    lines = []
    for pair in test_pairs:
        tid = pair["test_id"]
        merchant_id = pair["merchant_id"]
        trigger_id = pair["trigger_id"]
        customer_id = pair.get("customer_id")

        # Look up contexts
        merchant_entry = bot_contexts.get(("merchant", merchant_id))
        trigger_entry = bot_contexts.get(("trigger", trigger_id))

        if not merchant_entry or not trigger_entry:
            print(f"  SKIP {tid}: missing contexts (merchant={bool(merchant_entry)}, trigger={bool(trigger_entry)})")
            continue

        merchant = merchant_entry["payload"]
        trigger = trigger_entry["payload"]

        category_slug = merchant.get("category_slug", "")
        cat_entry = bot_contexts.get(("category", category_slug))
        if not cat_entry:
            print(f"  SKIP {tid}: missing category '{category_slug}'")
            continue
        category = cat_entry["payload"]

        customer = None
        if customer_id:
            cust_entry = bot_contexts.get(("customer", customer_id))
            if cust_entry:
                customer = cust_entry["payload"]

        try:
            msg = compose(category, merchant, trigger, customer)
        except Exception as e:
            print(f"  ERROR {tid}: {e}")
            continue

        line = {
            "test_id": tid,
            "body": msg["body"],
            "cta": msg["cta"],
            "send_as": msg["send_as"],
            "suppression_key": msg["suppression_key"],
            "rationale": msg["rationale"],
        }
        lines.append(line)

        kind = trigger.get("kind", "unknown")
        name = merchant.get("identity", {}).get("name", "unknown")
        llm_used = "LLM" if os.getenv("LLM_API_KEY") else "fallback"
        print(f"  {tid} [{kind}] -> {name[:40]} ({llm_used})")

    # Write submission.jsonl
    out_path = Path(__file__).parent / "submission.jsonl"
    with open(out_path, "w", encoding="utf-8") as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    print(f"\nWrote {len(lines)} lines to {out_path}")


if __name__ == "__main__":
    main()