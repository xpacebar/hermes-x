"""
HERMES X — Phase 6 Adversarial Financial Governance & Regression Test Suite.

All tests use isolated temporary directories, mocked upstream modules, and
zero real provider API calls.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import hermes_x.core.runtime_bootstrap as rb
from hermes_x.core.cost_guard import CostGuard
from hermes_x.core.runtime_bootstrap import _extract_token_usage
from hermes_x.governance import manage_models_tool
from hermes_x.governance.manage_models_tool import manage_models
from hermes_x.providers.provider_health import ProviderHealth
from hermes_x.providers.provider_router import ProviderRouter
from hermes_x.registry.model_registry import ModelPricing, ModelRegistry, RegistryEntry
from hermes_x.registry.policy_engine import PolicyEngine


@pytest.fixture
def p6_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "hermes_home"
    home.mkdir(parents=True, exist_ok=True)
    pol = home / "model_policy.yaml"
    pol.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "cost_controls": {
                    "per_task_hard_ceiling_usd": 2.00,
                    "hard_monthly_ceiling_usd": 3.00,
                    "warning_threshold_usd": 2.00,
                    "allow_unknown_pricing": False,
                    "allow_stale_pricing": False,
                    "require_approval_for_all_paid": True,
                    "department_monthly_limits": {
                        "coding": 1.50,
                        "research": 2.50,
                        "orchestrator": 3.00,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    ModelRegistry.reset_instance()
    PolicyEngine.reset_instance()
    CostGuard.reset_instance()
    ProviderHealth.reset_instance()
    ProviderRouter.reset_instance()
    manage_models_tool._PENDING_APPROVALS.clear()

    reg = ModelRegistry.get_instance()
    reg._entries["paid/test-pro"] = RegistryEntry(
        id="paid/test-pro",
        name="Paid Test Pro",
        family="paid",
        pricing=ModelPricing(
            prompt_per_million=10.0,
            completion_per_million=20.0,
            pricing_known=True,
            pricing_status="verified_paid",
        ),
        stale_mode=False,
    )
    reg._entries["paid/cheap"] = RegistryEntry(
        id="paid/cheap",
        name="Paid Cheap",
        family="paid",
        pricing=ModelPricing(
            prompt_per_million=1.0,
            completion_per_million=2.0,
            pricing_known=True,
            pricing_status="verified_paid",
        ),
        stale_mode=False,
    )
    yield home
    ModelRegistry.reset_instance()
    PolicyEngine.reset_instance()
    CostGuard.reset_instance()
    ProviderHealth.reset_instance()
    ProviderRouter.reset_instance()
    manage_models_tool._PENDING_APPROVALS.clear()


# ---------------------------------------------------------------------------
# P5-CG-001: Missing, Invalid, Zero, and Normal Usage Extraction & Settlement
# ---------------------------------------------------------------------------

def test_extract_token_usage_distinguishes_missing_invalid_zero_normal():
    assert _extract_token_usage({}) is None
    assert _extract_token_usage({"usage": None}) is None
    assert _extract_token_usage({"usage": {"prompt_tokens": 10}}) is None
    assert _extract_token_usage({"usage": {"prompt_tokens": -1, "completion_tokens": 5}}) is None
    assert _extract_token_usage({"usage": {"prompt_tokens": True, "completion_tokens": 5}}) is None
    assert _extract_token_usage({"usage": {"prompt_tokens": "bad", "completion_tokens": 5}}) is None
    assert _extract_token_usage({"usage": {"prompt_tokens": 0, "completion_tokens": 0}}) == (0, 0)
    assert _extract_token_usage({"usage": {"prompt_tokens": 120, "completion_tokens": 45}}) == (120, 45)


@pytest.mark.parametrize(
    "response_payload,expected_min_settled",
    [
        ({"choices": [{"message": {"content": "no usage"}}]}, 0.10),  # Missing usage -> conservative reserved_usd
        ({"usage": {"prompt_tokens": "invalid", "completion_tokens": 10}}, 0.10),  # Malformed -> conservative
        ({"usage": {"prompt_tokens": 0, "completion_tokens": 0}}, 0.0),  # Explicit valid zero -> $0.00
        ({"usage": {"prompt_tokens": 1000, "completion_tokens": 1000}}, 0.03),  # Normal usage -> $0.03
    ],
)
def test_runtime_middleware_usage_settlement_cases(p6_env: Path, response_payload: dict, expected_min_settled: float):
    fake_mw = ModuleType("hermes_cli.middleware")
    fake_mw.run_llm_execution_middleware = lambda req, nxt, **ctx: response_payload
    fake_cli = ModuleType("hermes_cli")
    fake_cli.middleware = fake_mw

    with patch.dict(sys.modules, {"hermes_cli": fake_cli, "hermes_cli.middleware": fake_mw}):
        rb._install_llm_execution_hook()
        fake_mw.run_llm_execution_middleware(
            {"max_tokens": 5000},  # 5000 * $20/M = $0.10 reserved
            lambda r: r,
            provider="openrouter",
            model="paid/test-pro",
            department="coding",
            session_id="sess-u1",
        )
    summary = CostGuard.get_instance().get_accounting_summary("coding")
    assert summary["actual_monthly_usd"] == pytest.approx(expected_min_settled)
    assert summary["unresolved_reservations"] == 0


# ---------------------------------------------------------------------------
# P5-CG-002: TTL Race, Lease Extension, Late Settlement, Restart, Idempotency
# ---------------------------------------------------------------------------

def test_ttl_expiry_prevents_double_spend_and_allows_late_settlement(p6_env: Path):
    cg = CostGuard.get_instance()
    # coding limit is $1.50
    ok_a, rid_a, _ = cg.reserve_budget("tA", "coding", "paid/test-pro", 1.00, ttl_seconds=0.05)
    assert ok_a is True
    time.sleep(0.1)

    # Request B tries to reserve $1.00 while A is still active/UNCERTAIN -> MUST BE BLOCKED!
    ok_b, _, _ = cg.reserve_budget("tB", "coding", "paid/test-pro", 1.00, ttl_seconds=60.0)
    assert ok_b is False

    # Request A finishes late and settles for $0.40 -> succeeds, records $0.40, frees $0.60!
    s_ok, s_cost, _ = cg.settle_reservation(rid_a, actual_cost_usd=0.40, input_tokens=100, output_tokens=100)
    assert s_ok is True and s_cost == pytest.approx(0.40)

    # Now Request B can reserve $1.00 ($0.40 + $1.00 = $1.40 <= $1.50)
    ok_b2, rid_b2, _ = cg.reserve_budget("tB", "coding", "paid/test-pro", 1.00, ttl_seconds=60.0)
    assert ok_b2 is True
    assert cg.release_reservation(rid_b2, confirmed_no_charge=True) is True


def test_reservation_heartbeat_and_idempotent_settle_release(p6_env: Path):
    cg = CostGuard.get_instance()
    ok, rid, _ = cg.reserve_budget("t-hb", "coding", "paid/test-pro", 0.50, ttl_seconds=0.08)
    assert ok is True
    assert cg.extend_reservation(rid, ttl_seconds=30.0) is True
    time.sleep(0.1)
    # Still RESERVED because lease was extended
    summary = cg.get_accounting_summary("coding")
    assert summary["active_reservations"] == 1
    assert summary["uncertain_reservations"] == 0

    # Idempotent settle
    assert cg.settle_reservation(rid, actual_cost_usd=0.20)[:2] == (True, pytest.approx(0.20))
    assert cg.settle_reservation(rid, actual_cost_usd=0.20)[:2] == (True, pytest.approx(0.20))
    assert cg.get_accounting_summary("coding")["actual_monthly_usd"] == pytest.approx(0.20)

    # Idempotent release
    ok2, rid2, _ = cg.reserve_budget("t-rel", "coding", "paid/test-pro", 0.25)
    assert ok2 is True
    assert cg.release_reservation(rid2, confirmed_no_charge=True) is True
    assert cg.release_reservation(rid2, confirmed_no_charge=True) is True


def test_provider_timeout_uncertain_and_restart_recovery(p6_env: Path):
    cg = CostGuard.get_instance()
    ok, rid, _ = cg.reserve_budget("t-to", "coding", "paid/test-pro", 1.20)
    assert ok is True
    # Timeout with uncertain execution status -> holds $1.20 conservatively
    assert cg.release_reservation(rid, reason="failed:timeout", confirmed_no_charge=False) is True

    # Simulate application restart
    CostGuard.reset_instance()
    cg2 = CostGuard.get_instance()
    summary = cg2.get_accounting_summary("coding")
    assert summary["uncertain_reservations"] == 1
    assert summary["department_remaining_usd"] == pytest.approx(0.30)

    # Operator reconciles after confirming no charge
    rec_ok, _ = cg2.reconcile_uncertain_reservation(rid, no_charge=True)
    assert rec_ok is True
    assert cg2.get_accounting_summary("coding")["department_remaining_usd"] == pytest.approx(1.50)


# ---------------------------------------------------------------------------
# P5-CG-003: Failover Financial Governance
# ---------------------------------------------------------------------------

def test_failover_enforces_budgets_and_free_only_policy(p6_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-mock-12345678")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-mock-12345678")

    fake_cch = ModuleType("agent.chat_completion_helpers")
    fake_cch.try_activate_fallback = lambda agent, reason=None: False
    fake_aux = ModuleType("agent.auxiliary_client")
    fake_aux.resolve_provider_client = lambda prov, model=None, **kw: (object(), model)
    fake_agent_pkg = ModuleType("agent")
    fake_agent_pkg.chat_completion_helpers = fake_cch
    fake_agent_pkg.auxiliary_client = fake_aux

    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent_pkg,
            "agent.chat_completion_helpers": fake_cch,
            "agent.auxiliary_client": fake_aux,
        },
    ):
        rb._install_fallback_hook()
        agent_obj = SimpleNamespace(provider="openrouter", model="nvidia/nemotron-3-ultra-550b-a55b:free", _department="coding", max_tokens=4096)
        assert fake_cch.try_activate_fallback(agent_obj, reason="billing") is True
        assert agent_obj.provider == "nvidia-direct"
        assert hasattr(agent_obj, "_active_failover_reservation_id")

        # Now exhaust coding department budget ($1.50) and test paid fallback blocked
        cg = CostGuard.get_instance()
        cg.record_usage("s1", "coding", "paid/test-pro", 1.45)
        reg = ModelRegistry.get_instance()
        paid_p = ModelPricing(
            prompt_per_million=10.0, completion_per_million=20.0, pricing_known=True, pricing_status="verified_paid"
        )
        reg._entries["nvidia-direct:nvidia/nemotron-3-ultra-550b-a55b"].pricing = paid_p
        reg._entries["nvidia-direct:mistralai/codestral-22b-instruct-v0.1"].pricing = paid_p
        ProviderHealth.reset_instance()
        ProviderRouter.reset_instance()
        agent_obj2 = SimpleNamespace(provider="openrouter", model="nvidia/nemotron-3-ultra-550b-a55b:free", _department="coding", max_tokens=8192)
        assert fake_cch.try_activate_fallback(agent_obj2, reason="billing") is False

        # Free-only mode blocks paid fallback
        pol = p6_env / "model_policy.yaml"
        pol.write_text(yaml.safe_dump({"cost_controls": {"per_task_hard_ceiling_usd": 0.0, "free_only": True}}), encoding="utf-8")
        agent_obj3 = SimpleNamespace(provider="openrouter", model="paid/test-pro", _department="research", max_tokens=4096)
        assert fake_cch.try_activate_fallback(agent_obj3, reason="billing") is False


# ---------------------------------------------------------------------------
# P5-CG-004: Monthly Accounting Across Boundaries
# ---------------------------------------------------------------------------

def test_monthly_accounting_across_month_boundaries(p6_env: Path):
    cg = CostGuard.get_instance()
    nov_ts = 1763596800.0  # 2025-11-20 UTC
    dec_ts = 1764633600.0  # 2025-12-02 UTC

    assert cg.record_usage("long-sess", "coding", "paid/test-pro", 1.20, recorded_at=nov_ts) is True
    assert cg.record_usage("long-sess", "coding", "paid/cheap", 0.10, recorded_at=dec_ts) is True
    assert cg.record_usage("long-sess", "research", "paid/test-pro", 0.50, recorded_at=dec_ts) is True

    nov_coding = cg.get_current_month_department_spend("coding", billing_month="2025-11")
    dec_coding = cg.get_current_month_department_spend("coding", billing_month="2025-12")
    dec_summary = cg.get_accounting_summary("coding", billing_month="2025-12")

    assert nov_coding == pytest.approx(1.20)
    assert dec_coding == pytest.approx(0.10)
    assert dec_summary["actual_monthly_usd"] == pytest.approx(0.60)


# ---------------------------------------------------------------------------
# P5-CG-005, P5-GOV-001, P5-PRV-001: Stale Pricing, Cheap Paid Approval, Free Verification
# ---------------------------------------------------------------------------

def test_stale_pricing_cheap_paid_approval_and_free_verification(p6_env: Path, monkeypatch: pytest.MonkeyPatch):
    cg = CostGuard.get_instance()
    reg = ModelRegistry.get_instance()

    # Stale pricing rejected by default
    reg._entries["nvidia/nemotron-3-ultra-550b-a55b:free"].stale_mode = True
    ok_s, _, _, conf_s = cg.estimate_request_cost_detailed("nvidia/nemotron-3-ultra-550b-a55b:free")
    assert ok_s is False and conf_s == "rejected_stale"

    # With allow_stale_pricing=True, uses conservative fallback
    ok_sc, est_sc, _, conf_sc = cg.estimate_request_cost_detailed("nvidia/nemotron-3-ultra-550b-a55b:free", allow_stale_pricing=True)
    assert ok_sc is True and est_sc == pytest.approx(0.50) and conf_sc == "stale_conservative"

    # Cheap paid model ($1/$2) requires approval
    res_cheap = json.loads(manage_models(action="set_department_model", target="coding", model_slug="paid/cheap"))
    assert res_cheap["status"] == "pending_approval"

    # NVIDIA-direct / Google-direct cannot be classified as free when stale or unverified
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-mock-12345678")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaMockKey12345678")
    reg._entries["nvidia-direct:nvidia/nemotron-3-ultra-550b-a55b"].stale_mode = True
    reg._entries["google-direct:gemini-3.5-flash-lite"].pricing = ModelPricing(
        prompt_per_million=0.0, completion_per_million=0.0, pricing_known=False, pricing_status="unknown"
    )
    router = ProviderRouter(health=ProviderHealth(state_path=p6_env / "state" / "ph.json"))
    assert router.get_candidate("nvidia-direct:nvidia/nemotron-3-ultra-550b-a55b", allow_paid=False) is None
    assert router.get_candidate("google-direct:gemini-3.5-flash-lite", allow_paid=False) is None

