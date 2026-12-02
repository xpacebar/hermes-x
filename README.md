# HERMES X

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)

**HERMES X** is an open-source, multi-provider autonomous agent runtime and governance layer maintained by [Xpacebar](https://github.com/xpacebar).

Derived from the upstream Hermes Agent architecture by Nous Research, HERMES X adds 4-tier provider failover, a dynamic model registry with 8-tier policy precedence, CostGuard SQLite budget reservations, and owner-gated Telegram administration.

---

## How HERMES X Differs from Upstream Hermes Agent

- **4-Tier Provider Failover**: Deterministic routing across OpenRouter, NVIDIA NIM Direct, Google Gemini Direct, and Alibaba DashScope International with per-provider cooldowns, exponential backoff, and jitter.
- **8-Tier Model Governance**: Deterministic `PolicyEngine` resolution (`once_model` -> `task` -> `project` -> `workflow` -> `skill` -> `role` -> `department` -> `company`) with atomic YAML snapshots and rollback.
- **CostGuard Financial Governance**: Pre-execution cost estimation, atomic SQLite reservation ledger (`cost_reservations`), per-task/department/monthly ceilings, and post-call settlement.
- **Telegram Governance Commands**: Owner-allowlisted slash commands (`/models`, `/model-status`, `/model-assignments`, `/model-set`, `/model-rollback`, `/model-costs`) with strict deny-by-default authorization.
- **Non-Invasive Runtime Integration**: Hooks upstream `hermes-agent` via `sitecustomize.py` (`HERMES_X_DISABLE_SITECUSTOMIZE=1` to opt out) while remaining independently importable as `hermes_x`.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the system diagram and module breakdown.

---

## Quickstart

### 1. Prerequisites
- Python 3.11 or 3.12 (or Docker & Docker Compose)
- API key for at least one supported provider (OpenRouter, NVIDIA NIM, Google Gemini, or Alibaba DashScope)

### 2. Installation

```bash
git clone https://github.com/xpacebar/hermes-x.git
cd hermes-x
python -m venv venv
source venv/bin/activate  # On Windows: .\venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e . --no-deps
```

### 3. Configuration

Copy the environment and configuration templates:

```bash
cp .env.example .env
cp config/config.template.yaml config/config.yaml
# Optional: config/model_policy.yaml is pre-populated; use config/model_policy.template.yaml for a minimal starter:
# cp config/model_policy.template.yaml config/model_policy.yaml
```

Edit `.env` with your provider API keys and optional Telegram settings:

```env
OPENROUTER_API_KEY=your_key_here
NVIDIA_API_KEY=your_key_here
GOOGLE_API_KEY=your_key_here
DASHSCOPE_API_KEY=your_key_here

# Telegram Gateway (Optional — deny-by-default when unset)
TELEGRAM_BOT_TOKEN=your_bot_token_here
TELEGRAM_OWNER_ID=your_numeric_user_id
```

> **Security Note**: `API_SERVER_HOST` defaults to `127.0.0.1` in `.env.example`. Always configure a strong `API_SERVER_KEY` and reverse-proxy authentication before binding to `0.0.0.0`.

---

## Provider Setup & Free-Tier Limitations

HERMES X supports four provider backends:
1. **OpenRouter** (`OPENROUTER_API_KEY`) — Aggregator supporting `:free` models and paid models.
2. **NVIDIA NIM Direct** (`NVIDIA_API_KEY`) — `https://integrate.api.nvidia.com/v1`
3. **Google Gemini Direct** (`GOOGLE_API_KEY`) — `https://generativelanguage.googleapis.com/v1beta/openai/`
4. **Alibaba DashScope International** (`DASHSCOPE_API_KEY`) — `https://dashscope-intl.aliyuncs.com/compatible-mode/v1`

**Important Free-Tier Disclaimers:**
- Free-tier model availability, pricing, and endpoints may change at any time without notice.
- All providers enforce their own quotas and rate limits (RPM, RPD, token limits).
- You must supply your own provider API keys.
- Models currently listed as free may become paid or unavailable; HERMES X does **not** guarantee unlimited or permanent free model access.

---

## CostGuard Configuration

Spending limits are configured in `model_policy.yaml` (under `$HERMES_HOME/model_policy.yaml` or `config/model_policy.yaml`):

```yaml
cost_controls:
  per_task_hard_ceiling_usd: 2.50   # Set to 0.0 for strict free-only mode
  hard_monthly_ceiling_usd: 150.0
  warning_threshold_usd: 100.0
  allow_unknown_pricing: false      # Reject unlisted/unknown-priced models by default
  department_monthly_limits:
    orchestrator: 35.0
    coding_and_qa: 30.0
    research: 20.0
```

- **Strict Free-Only Mode**: Setting `per_task_hard_ceiling_usd: 0.0` blocks all paid and unknown-priced requests.
- **Limitations & Disclosures**:
  - **External Billing**: CostGuard enforces limits based on `ModelRegistry` pricing and provider-returned token usage. It cannot guarantee a hard external billing cap if a provider changes pricing between catalog syncs or omits token usage metadata (missing usage falls back conservatively to the reserved amount).
  - **Single-Host SQLite Scope**: The transactional reservation ledger (`cost_reservations` and `cost_settlements` in `state.db`) is thread-safe and multi-process-safe on a single host, but cannot coordinate budgets across separate hosts that do not share a filesystem.
  - **Test Suite Scope**: Automated tests in `tests/` verify `hermes_x` logic directly using mocked upstream `hermes-agent` hooks and mocked provider responses (no live paid API calls are made in CI).

---

## Telegram Administration

When `TELEGRAM_OWNER_ID` (or `config.yaml` allowlist) is configured, the owner can run:
- `/models [category|query]` — Search the model registry
- `/model-status` — Inspect active global model, fallback, and task cap
- `/model-assignments` — View department and skill model matrix
- `/model-set <department> <model_slug>` — Atomically update department policy
- `/model-rollback` — Revert to the previous policy snapshot
- `/model-costs` — View tracked spend from `state.db`

If `TELEGRAM_OWNER_ID` and allowlists are empty, all administrative commands are **denied by default**.

---

## Docker & Development Launchers

```bash
# Development mode (uses compose.yaml + compose.dev.yaml, binds 127.0.0.1:8642)
./scripts/start_hermes.sh dev        # Linux/macOS
.\scripts\start_hermes.ps1 -Mode dev # Windows

# Production mode (uses compose.yaml + compose.prod.yaml, no exposed host ports)
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

---

## Running Tests

```bash
python scripts/verify_environment.py
pytest -v tests/
```

---

## Attribution & License

HERMES X is open-source software licensed under the [MIT License](LICENSE).

Derived from the Hermes Agent project by Nous Research (Copyright 2025 Nous Research). Enhancements, provider routing, governance, and distribution by Xpacebar (Copyright 2026 Xpacebar). See [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for details.
