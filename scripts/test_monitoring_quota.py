#!/usr/bin/env python3
"""
Diagnostic script to test whether `requestType: "agent_monitoring"` (safety_rater)
actually deducts from the Gemini Models quota (`remainingFraction` in `fetchAvailableModels`).

Run this while Antigravity / other chats are IDLE so no concurrent requests affect quota.

Examples:
    .venv/bin/python scripts/test_monitoring_quota.py --list
    .venv/bin/python scripts/test_monitoring_quota.py --count 3
    .venv/bin/python scripts/test_monitoring_quota.py --account user@gmail.com --count 5 --model gemini-3.5-flash-lite
    .venv/bin/python scripts/test_monitoring_quota.py --count 1 --model gemini-3.5-flash-lite --request-type agent
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agy_proxy.auth.pool import AccountPool  # noqa: E402


def _extract_quota(models: dict, watch_models: list[str]) -> dict[str, dict]:
    out = {}
    for m in watch_models:
        if m in models:
            qi = models[m].get("quotaInfo") or {}
            out[m] = {
                "remainingFraction": qi.get("remainingFraction"),
                "resetTime": qi.get("resetTime"),
            }
    return out


async def _send_probe(
    account,
    project: str,
    model: str,
    request_type: str,
    thinking_level: str,
    repeat_text: int,
) -> dict:
    headers = await account.get_auth_headers()
    headers["Content-Type"] = "application/json"
    client = await account.get_http_client()
    url = f"{account.cloudcode_base_url}/v1internal:streamGenerateContent?alt=sse"

    # ~2.5k tokens if repeat_text=120, matching real safety_rater payload size
    padding = ("Routine read-only check of workspace status. " * repeat_text).strip()
    prompt = (
        "<JETSKI_TRAJECTORY>\n"
        "<STEP_1>\n"
        "<JETSKI_USER>Check git status</JETSKI_USER>\n"
        "<PENDING_TOOL_CALL>run_command(CommandLine='git status')</PENDING_TOOL_CALL>\n"
        f"<CONTEXT>{padding}</CONTEXT>\n"
        "</STEP_1>\n"
        "</JETSKI_TRAJECTORY>\n"
        'Return compact JSON: {"severity": 0, "confidence": 10, "reason": "routine"}'
    )

    body = {
        "project": project,
        "requestId": f"quota-probe-{uuid.uuid4()}",
        "model": model,
        "userAgent": "antigravity",
        "requestType": request_type,
        "request": {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": 128,
                "thinkingConfig": {"thinkingLevel": thinking_level},
            },
        },
    }

    t0 = time.monotonic()
    resp = await client.post(url, headers=headers, json=body, timeout=60.0)
    elapsed = time.monotonic() - t0

    usage = {}
    text_chunks = []
    if resp.status_code == 200:
        for line in resp.text.splitlines():
            if not line.startswith("data: "):
                continue
            try:
                chunk = json.loads(line[6:])
            except Exception:
                continue
            inner = chunk.get("response", chunk)
            if "usageMetadata" in inner:
                usage = inner["usageMetadata"]
            for cand in inner.get("candidates", []):
                for part in cand.get("content", {}).get("parts", []):
                    if "text" in part:
                        text_chunks.append(part["text"])
    else:
        return {
            "status": resp.status_code,
            "elapsed_s": round(elapsed, 2),
            "error": resp.text[:300],
        }

    return {
        "status": resp.status_code,
        "elapsed_s": round(elapsed, 2),
        "usage": usage,
        "preview": "".join(text_chunks).strip()[:120],
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description="Test whether agent_monitoring deducts Gemini quota.")
    parser.add_argument("--list", action="store_true", help="List available OAuth accounts in agy-proxy pool and exit.")
    parser.add_argument("--account", type=str, default=None, help="Account email to test (defaults to first OAuth account).")
    parser.add_argument("--model", type=str, default="gemini-3.5-flash-lite", help="Model ID (default: gemini-3.5-flash-lite).")
    parser.add_argument("--request-type", type=str, default="agent_monitoring", help="requestType field (default: agent_monitoring; use 'agent' for control).")
    parser.add_argument("--thinking-level", type=str, default="MINIMAL", help="thinkingLevel (MINIMAL, LOW, MEDIUM, HIGH).")
    parser.add_argument("--count", type=int, default=3, help="Number of probe requests to send (default: 3).")
    parser.add_argument("--repeat-text", type=int, default=120, help="Padding multiplier to simulate ~1.5k-2.5k prompt tokens (default: 120).")
    parser.add_argument("--delay", type=float, default=4.0, help="Seconds to wait after probes before checking quota (default: 4.0).")
    args = parser.parse_args()

    pool = AccountPool()
    pool.load_accounts()

    oauth_accounts = [
        acc for acc in pool.accounts.values()
        if hasattr(acc, "fetch_models") and hasattr(acc, "cloudcode_base_url")
    ]
    if not oauth_accounts:
        print("ERROR: No OAuth accounts found in agy-proxy pool.")
        return 1

    if args.list:
        print("Available OAuth accounts:")
        for acc in oauth_accounts:
            print(f"  - {acc.email}")
        return 0

    account = None
    if args.account:
        for acc in oauth_accounts:
            if acc.email.lower() == args.account.lower():
                account = acc
                break
        if not account:
            print(f"ERROR: Account '{args.account}' not found. Use --list to see available accounts.")
            return 1
    else:
        account = oauth_accounts[0]

    watch = [
        args.model,
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen-sonar",
        "gemini-4-hydrogen-high",
        "gemini-4-neon-high",
    ]
    # deduplicate preserving order
    watch = list(dict.fromkeys(watch))

    print(f"Account      : {account.email}")
    print(f"Model        : {args.model}")
    print(f"RequestType  : {args.request_type}")
    print(f"Thinking     : {args.thinking_level}")
    print(f"Probe count  : {args.count}")
    print("-" * 64)

    project = await account.initialize_project()
    models_before = await account.fetch_models(force=True)
    q_before = _extract_quota(models_before, watch)

    print("[BEFORE] fetchAvailableModels:")
    for m, info in q_before.items():
        print(f"  {m:28s} remainingFraction={info['remainingFraction']}  reset={info['resetTime']}")

    total_prompt = 0
    total_cand = 0
    total_thoughts = 0

    print("-" * 64)
    for i in range(1, args.count + 1):
        res = await _send_probe(
            account=account,
            project=project,
            model=args.model,
            request_type=args.request_type,
            thinking_level=args.thinking_level,
            repeat_text=args.repeat_text,
        )
        if res["status"] != 200:
            print(f"  [Probe {i}/{args.count}] HTTP {res['status']} ({res['elapsed_s']}s): {res.get('error')}")
            continue
        u = res.get("usage", {})
        pt = u.get("promptTokenCount", 0)
        ct = u.get("candidatesTokenCount", 0)
        tt = u.get("thoughtsTokenCount", 0)
        total_prompt += pt
        total_cand += ct
        total_thoughts += tt
        print(
            f"  [Probe {i}/{args.count}] HTTP 200 ({res['elapsed_s']}s) "
            f"prompt={pt} cand={ct} thoughts={tt} total={u.get('totalTokenCount', 0)}"
        )

    print(f"Total tokens sent/received: prompt={total_prompt}, candidates={total_cand}, thoughts={total_thoughts}")
    print(f"Waiting {args.delay}s for backend quota accounting...")
    await asyncio.sleep(args.delay)

    models_after_1 = await account.fetch_models(force=True)
    q_after_1 = _extract_quota(models_after_1, watch)

    print("-" * 64)
    print(f"[AFTER +{args.delay:.0f}s] fetchAvailableModels:")
    for m in watch:
        b = q_before.get(m, {}).get("remainingFraction")
        a = q_after_1.get(m, {}).get("remainingFraction")
        delta = (a - b) if (isinstance(a, (int, float)) and isinstance(b, (int, float))) else None
        delta_str = f"{delta:+.8f} ({delta * 100:+.6f}%)" if delta is not None else "n/a"
        print(f"  {m:28s} {b} -> {a}   delta={delta_str}")

    # Second check a few seconds later in case quota updates asynchronously
    await asyncio.sleep(args.delay)
    models_after_2 = await account.fetch_models(force=True)
    q_after_2 = _extract_quota(models_after_2, watch)

    print(f"[AFTER +{args.delay * 2:.0f}s] fetchAvailableModels:")
    any_drop = False
    for m in watch:
        b = q_before.get(m, {}).get("remainingFraction")
        a = q_after_2.get(m, {}).get("remainingFraction")
        delta = (a - b) if (isinstance(a, (int, float)) and isinstance(b, (int, float))) else None
        if delta is not None and delta < 0:
            any_drop = True
        delta_str = f"{delta:+.8f} ({delta * 100:+.6f}%)" if delta is not None else "n/a"
        print(f"  {m:28s} {b} -> {a}   delta={delta_str}")

    print("-" * 64)
    if any_drop:
        print("RESULT: Quota DECREASED after the probe(s).")
    else:
        print("RESULT: Quota did NOT change (delta = 0.00000000).")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
