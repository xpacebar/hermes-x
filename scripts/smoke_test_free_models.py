"""
HERMES X — Free Models Smoke Testing Utility
Tests OpenRouter free models for chat completions and function/tool-calling compatibility.
"""
import os
import urllib.request
import json
import time
from pathlib import Path
from dotenv import load_dotenv

# Load environment
for candidate_env in [Path(".env"), Path("hermes_home/.env")]:
    if candidate_env.exists():
        load_dotenv(candidate_env)
        break

o_key = os.getenv("OPENROUTER_API_KEY", "")

if not o_key:
    print("Warning: OPENROUTER_API_KEY is not set. Smoke test requires a valid OpenRouter API key.")

models_to_test = [
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "cohere/north-mini-code:free",
    "poolside/laguna-s-2.1:free",
    "thinkingmachines/inkling:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "liquid/lfm-2.5-2.6b:free",
    "recursive/flint-v1.0:free",
    "openrouter/free",
]

tools = [{
    "type": "function",
    "function": {
        "name": "lookup_data",
        "description": "Look up records from database",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"]
        }
    }
}]

results = []

for mid in models_to_test:
    url = "https://openrouter.ai/api/v1/chat/completions"
    payload = json.dumps({
        "model": mid,
        "messages": [
            {"role": "user", "content": "Please look up the record 'Sample Record' using the lookup_data tool."}
        ],
        "tools": tools,
        "max_tokens": 150,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {o_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/xpacebar/hermes-x",
            "X-Title": "HERMES X Distribution",
        }
    )

    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode("utf-8"))
            elapsed = time.time() - t0
            msg = res["choices"][0]["message"]
            tc = msg.get("tool_calls")
            content = msg.get("content")
            has_tool_call = bool(tc and len(tc) > 0 and tc[0].get("function", {}).get("name") == "lookup_data")
            print(f"[SUCCESS] {mid:<42} | {elapsed:.2f}s | ToolCall: {has_tool_call} | Content: {bool(content)}")
            results.append({
                "id": mid,
                "status": "available",
                "tool_calling_verified": has_tool_call,
                "latency_sec": round(elapsed, 2),
                "detail": "OK"
            })
    except urllib.error.HTTPError as e:
        elapsed = time.time() - t0
        body = e.read().decode("utf-8", errors="ignore")
        print(f"[FAILED]  {mid:<42} | {elapsed:.2f}s | HTTP {e.code} | {body[:60]}")
        results.append({
            "id": mid,
            "status": "failed",
            "tool_calling_verified": False,
            "latency_sec": round(elapsed, 2),
            "detail": f"HTTP {e.code}: {body[:60]}"
        })
    except Exception as e:
        elapsed = time.time() - t0
        print(f"[ERROR]   {mid:<42} | {elapsed:.2f}s | Error: {e}")
        results.append({
            "id": mid,
            "status": "error",
            "tool_calling_verified": False,
            "latency_sec": round(elapsed, 2),
            "detail": str(e)
        })

print("\nSmoke Test Complete.")

