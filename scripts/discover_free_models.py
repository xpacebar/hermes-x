"""
HERMES X — Free Models Discovery Utility
Queries OpenRouter API for currently available free-tier models (:free tag)
and generates a structured inventory report.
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

url = "https://openrouter.ai/api/v1/models"
headers = {"User-Agent": "hermes-x/1.0"}
if o_key:
    headers["Authorization"] = f"Bearer {o_key}"

req = urllib.request.Request(url, headers=headers)

try:
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
except Exception as e:
    print(f"Failed to fetch catalog from OpenRouter: {e}")
    exit(1)

models = data.get("data", [])
free_models = []
verified_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

for m in models:
    m_id = m.get("id", "")
    pricing = m.get("pricing", {}) or {}
    try:
        p_in = float(pricing.get("prompt", -1))
        p_out = float(pricing.get("completion", -1))
        is_zero_priced = (p_in == 0.0 and p_out == 0.0)
    except (TypeError, ValueError):
        is_zero_priced = False

    if is_zero_priced and (":free" in m_id or m_id == "openrouter/free"):
        params = m.get("supported_parameters", [])
        arch = m.get("architecture", {})
        modality = arch.get("modality", "")
        free_models.append({
            "id": m_id,
            "name": m.get("name"),
            "context": m.get("context_length", 0),
            "max_output": m.get("top_provider", {}).get("max_completion_tokens") or 8192,
            "tools": "tools" in params or "function_call" in params,
            "vision": "image" in modality or "multimodal" in modality,
            "reasoning": "reasoning" in params or "reasoner" in m_id or "r1" in m_id,
            "pricing_verified_free": True,
            "last_verified_at": verified_at,
        })

print(f"Total free models found on OpenRouter: {len(free_models)}\n")
print(f"{'Model ID':<50} {'Context':<10} {'Tools':<7} {'Vision':<7} {'Reasoning':<10}")
print("-" * 90)
for fm in free_models:
    print(f"{fm['id']:<50} {str(fm['context']):<10} {str(fm['tools']):<7} {str(fm['vision']):<7} {str(fm['reasoning']):<10}")

out_path = Path("hermes_x/registry/data/free_models_inventory.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(free_models, f, indent=2)

print(f"\nInventory saved to {out_path}")

