# HERMES X Architecture

HERMES X extends upstream `hermes-agent` (`>=0.19.0`) via an optional runtime bootstrap layer (`sitecustomize.py` -> `hermes_x/core/runtime_bootstrap.py`) and can also be imported directly as a standalone Python package (`hermes_x`).

## System Flow

```mermaid
flowchart TD
    User["CLI / Telegram Gateway / Delegate Tool"] --> Bootstrap["runtime_bootstrap.py Hooks"]
    Bootstrap --> Policy["PolicyEngine (8-Tier Precedence)"]
    Bootstrap --> Router["ProviderRouter (4-Tier Failover)"]
    Router --> Health["ProviderHealth (Cooldowns, Backoff, Jitter)"]
    Policy --> Registry["ModelRegistry (Pricing & Capabilities)"]
    Bootstrap --> CostGuard["CostGuard (SQLite Reservation Ledger)"]
    CostGuard --> DB[("state.db: cost_reservations & session_model_usage")]
    Router --> P1["Tier 1: OpenRouter"]
    Router --> P2["Tier 2: NVIDIA NIM Direct"]
    Router --> P3["Tier 3: Google Gemini Direct"]
    Router --> P4["Tier 4: Alibaba DashScope Direct"]
```

## Core Subsystems

### 1. Upstream Compatibility (`sitecustomize.py` & `hermes_x/core/runtime_bootstrap.py`)
- Automatically hooks `agent.chat_completion_helpers.try_activate_fallback`, `agent.agent_init.init_agent`, `hermes_cli.middleware.run_llm_execution_middleware`, `gateway.run.GatewayRunner._handle_message`, and `tools.delegate_tool.delegate_task` when `hermes-agent` is installed.
- If `hermes-agent` is not installed, `hermes_x` imports cleanly without failing.
- Set `HERMES_X_DISABLE_SITECUSTOMIZE=1` to disable automatic startup hooking.

### 2. 8-Tier Policy Precedence (`hermes_x/registry/policy_engine.py`)
`PolicyEngine.resolve_model()` evaluates overrides deterministically from highest to lowest priority:
1. `once_model` (single-turn override)
2. `task_override` (task-specific override)
3. `project_override` (project override)
4. `workflow_override` (workflow override)
5. `departments.<dept>.skills.<skill>` (skill assignment)
6. `roles.<role>` (role default)
7. `departments.<dept>.primary_model` (department default)
8. `defaults.company_primary` (company root default)

Every policy mutation creates a timestamped snapshot in `HERMES_HOME/backups/policies/` and supports atomic rollback via `PolicyEngine.rollback()`.

### 3. 4-Tier Provider Failover & Health (`hermes_x/providers/`)
- **ProviderRouter** routes across OpenRouter, NVIDIA Direct, Google Gemini Direct, and Alibaba DashScope Direct.
- **ProviderHealth** tracks per-provider and per-model cooldowns, exponential backoff (`2^(n-2)`, capped at `8x` / `7200s`) with `±15%` jitter, sliding-window RPM/RPD counters, and permanent vs. transient failures (`401` -> `auth` 300s, `403` -> `auth_permanent` permanent unless quota-related `billing`, `429` -> `rate_limit` 60s, `402` -> `billing` 3600s).

### 4. Financial Governance (`hermes_x/core/cost_guard.py`)
See [HERMES_X_COSTGUARD_DESIGN.md](HERMES_X_COSTGUARD_DESIGN.md) or the CostGuard section in `README.md` for details on pre-execution estimation, atomic SQLite reservations (`cost_reservations`), post-execution settlement, and expiry recovery.

