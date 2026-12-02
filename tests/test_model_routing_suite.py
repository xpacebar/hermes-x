"""
HERMES X — Standalone Verification & Governance Test Suite.

Covers:
  1. Configuration & policy template integrity
  2. ModelRegistry loading, pricing status, malformed sync, and normalization
  3. PolicyEngine 8-tier precedence cascade and atomic rollback
  4. Telegram slash command authorization (deny-by-default, allowlist, malformed IDs, log sanitization)
  5. manage_models approval gates (free, paid, unknown, expired, mismatched token)
  6. CostGuard zero-ceiling, invalid budget rejection, estimation, and accounting
  7. CostGuard concurrent thread & multi-process SQLite atomic reservations
  8. CostGuard settlement, duplicate-settlement prevention, release, and TTL expiry recovery
  9. ProviderHealth error classification, exponential backoff, and recovery
 10. ProviderRouter 4-tier failover and free-only / paid-fallback protection
 11. Mocked upstream runtime_bootstrap integration hooks
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hermes_x.core.cost_guard import CostGuard
from hermes_x.core.runtime_bootstrap import _extract_token_usage
from hermes_x.governance import manage_models_tool
from hermes_x.governance.manage_models_tool import manage_models
from hermes_x.governance.model_commands import (
    handle_model_assignments_command,
    handle_model_costs_command,
    handle_model_rollback_command,
    handle_model_set_command,
    handle_model_status_command,
    handle_models_command,
)
from hermes_x.providers.candidates import ProviderCandidate
from hermes_x.providers.provider_health import COOLDOWN_DEFAULTS, ProviderHealth, ProviderStatus
from hermes_x.providers.provider_router import ProviderRouter
from hermes_x.registry.model_registry import ModelPricing, ModelRegistry
from hermes_x.registry.policy_engine import PolicyEngine

SYNTHETIC_OWNER_ID = "1000000001"
SYNTHETIC_ALLOWLIST_ID = "1000000002"
SYNTHETIC_UNAUTH_ID = "9999999999"


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Provide an isolated HERMES_HOME with clean policy, registry, and CostGuard."""
    home = tmp_path / "hermes_home"
    home.mkdir(parents=True, exist_ok=True)
    policy_path = home / "model_policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "policy_mode": "policy-based",
                "defaults": {
                    "company_primary": "nvidia/nemotron-3-ultra-550b-a55b:free",
                    "company_fallback": "nvidia/nemotron-3.5-super-vl:free",
                    "max_turn_cost_usd": 2.50,
                },
                "cost_controls": {
                    "per_task_hard_ceiling_usd": 2.50,
                    "hard_monthly_ceiling_usd": 150.0,
                    "warning_threshold_usd": 100.0,
                    "allow_unknown_pricing": False,
                    "department_monthly_limits": {
                        "orchestrator": 35.0,
                        "digital_agency": 50.0,
                        "coding": 30.0,
                    },
                },
                "roles": {"ceo": {"model": "nvidia/nemotron-3-ultra-550b-a55b:free"}},
                "departments": {
                    "orchestrator": {
                        "primary_model": "nvidia/nemotron-3-ultra-550b-a55b:free",
                        "fallback_models": ["nvidia-direct:nvidia/nemotron-3-ultra-550b-a55b"],
                    },
                    "digital_agency": {
                        "primary_model": "recursive/flint-v1.0:free",
                        "skills": {"demo_qa": {"model": "cohere/north-mini-code:free"}},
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
    yield home
    ModelRegistry.reset_instance()
    PolicyEngine.reset_instance()
    CostGuard.reset_instance()
    ProviderHealth.reset_instance()
    ProviderRouter.reset_instance()
    manage_models_tool._PENDING_APPROVALS.clear()


# ---------------------------------------------------------------------------
# 1. Configuration Integrity
# ---------------------------------------------------------------------------

def test_config_template_integrity():
    cfg_file = PROJECT_ROOT / "config" / "config.template.yaml"
    cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert cfg["model"]["default"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    prov_names = [p["name"] for p in cfg["custom_providers"]]
    assert {"nvidia-direct", "google-direct", "alibaba-direct"}.issubset(prov_names)
    assert "model_governance" in cfg["toolsets"]["enabled"]


# ---------------------------------------------------------------------------
# 2. ModelRegistry & Free-Tier Pricing Verification
# ---------------------------------------------------------------------------

def test_model_registry_direct_and_qwen_plus_unknown_pricing(isolated_env: Path):
    reg = ModelRegistry.get_instance()
    assert len(reg.list_models()) >= 10

    qwen_plus = ModelRegistry.get_model("alibaba-direct:qwen-plus")
    assert qwen_plus is not None
    assert qwen_plus.pricing.pricing_known is False
    assert qwen_plus.pricing.pricing_status == "unknown"

    prov, native = ModelRegistry.parse_compound_model_id("google-direct:gemini-2.0-flash-lite")
    assert (prov, native) == ("google-direct", "gemini-2.0-flash-lite")
    assert ModelRegistry.normalize_model_identifier("google/gemini-3.5-flash", "google-direct") == "gemini-3.5-flash"


def test_model_registry_malformed_sync_preserves_cache(isolated_env: Path):
    reg = ModelRegistry.get_instance()
    before_count = len(reg._entries)
    with patch("urllib.request.urlopen", side_effect=ValueError("malformed json")):
        assert reg.sync_catalog() is False
    assert len(reg._entries) == before_count
    assert any(e.stale_mode for e in reg._entries.values())


def test_model_registry_sync_verifies_pricing(isolated_env: Path):
    reg = ModelRegistry.get_instance()
    payload = {
        "data": [
            {
                "id": "test/fake-free:free",
                "name": "Fake Free",
                "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                "supported_parameters": ["tools"],
                "architecture": {"modality": "text->text"},
            },
            {
                "id": "test/missing-pricing:free",
                "name": "Missing Pricing",
                "pricing": {},
                "supported_parameters": ["tools"],
                "architecture": {"modality": "text->text"},
            },
        ]
    }

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(payload).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=_Resp()):
        assert reg.sync_catalog() is True

    fake_free = ModelRegistry.get_model("test/fake-free:free")
    assert fake_free is not None
    assert fake_free.pricing.pricing_status == "verified_paid"
    assert fake_free.pricing.prompt_per_million == 1.0

    missing_p = ModelRegistry.get_model("test/missing-pricing:free")
    assert missing_p is not None
    assert missing_p.pricing.pricing_known is False
    assert missing_p.pricing.pricing_status == "unknown"


# ---------------------------------------------------------------------------
# 3. PolicyEngine 8-Tier Precedence & Rollback
# ---------------------------------------------------------------------------

def test_policy_engine_8_tier_precedence_and_rollback(isolated_env: Path):
    pe = PolicyEngine.get_instance()
    assert pe.resolve_model(department="digital_agency", skill="demo_qa", role="ceo", workflow_override="wf", project_override="proj", task_override="task", once_model="once").tier == 1
    assert pe.resolve_model(department="digital_agency", skill="demo_qa", role="ceo", workflow_override="wf", project_override="proj", task_override="task").tier == 2
    assert pe.resolve_model(department="digital_agency", skill="demo_qa", role="ceo", workflow_override="wf", project_override="proj").tier == 3
    assert pe.resolve_model(department="digital_agency", skill="demo_qa", role="ceo", workflow_override="wf").tier == 4
    assert pe.resolve_model(department="digital_agency", skill="demo_qa", role="ceo").tier == 5
    assert pe.resolve_model(department="digital_agency", role="ceo").tier == 6
    assert pe.resolve_model(department="digital_agency").tier == 7
    assert pe.resolve_model(department="nonexistent").tier == 8

    PolicyEngine.set_department_model("digital_agency", "cohere/north-mini-code:free")
    assert PolicyEngine.get_policy()["departments"]["digital_agency"]["primary_model"] == "cohere/north-mini-code:free"
    ok, _ = PolicyEngine.rollback()
    assert ok is True
    assert PolicyEngine.get_policy()["departments"]["digital_agency"]["primary_model"] == "recursive/flint-v1.0:free"


# ---------------------------------------------------------------------------
# 4. Telegram Security & Commands
# ---------------------------------------------------------------------------

def test_telegram_authorization_matrix(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    # Missing owner ID + empty allowlist -> strict deny
    monkeypatch.delenv("TELEGRAM_OWNER_ID", raising=False)
    ev_unauth = SimpleNamespace(source=SimpleNamespace(user_id=SYNTHETIC_OWNER_ID), get_command_args=lambda: "", text="/models")
    assert "Unauthorized" in asyncio.run(handle_models_command(None, ev_unauth))

    # Malformed identity (None / empty / newline injection) -> denied & sanitized log
    ev_malformed = SimpleNamespace(source=SimpleNamespace(user_id=""), get_command_args=lambda: "", text="/models\nFAKE_LOG_ENTRY")
    assert "Unauthorized" in asyncio.run(handle_models_command(None, ev_malformed))
    sec_log = (isolated_env / "logs" / "security.log").read_text(encoding="utf-8")
    assert "\\nFAKE_LOG_ENTRY" in sec_log

    # Correct owner ID -> authorized
    monkeypatch.setenv("TELEGRAM_OWNER_ID", SYNTHETIC_OWNER_ID)
    ev_owner = SimpleNamespace(source=SimpleNamespace(user_id=SYNTHETIC_OWNER_ID), get_command_args=lambda: "", text="/models")
    assert "Hermes Model Discovery" in asyncio.run(handle_models_command(None, ev_owner))

    # Incorrect owner ID -> denied
    ev_wrong = SimpleNamespace(source=SimpleNamespace(user_id=SYNTHETIC_UNAUTH_ID), get_command_args=lambda: "", text="/models")
    assert "Unauthorized" in asyncio.run(handle_models_command(None, ev_wrong))

    # Configured allowlist in config.yaml -> authorized
    (isolated_env / "config.yaml").write_text(
        yaml.safe_dump({"gateway": {"telegram": {"allowlist": [SYNTHETIC_ALLOWLIST_ID]}}}),
        encoding="utf-8",
    )
    ev_allow = SimpleNamespace(source=SimpleNamespace(user_id=SYNTHETIC_ALLOWLIST_ID), get_command_args=lambda: "", text="/model-status")
    assert "HERMES X Model Infrastructure Status" in asyncio.run(handle_model_status_command(None, ev_allow))
    assert "HERMES X Departmental Model Matrix" in asyncio.run(handle_model_assignments_command(None, ev_allow))
    assert "Model Telemetry" in asyncio.run(handle_model_costs_command(None, ev_allow))

    ev_set = SimpleNamespace(source=SimpleNamespace(user_id=SYNTHETIC_OWNER_ID), get_command_args=lambda: "digital_agency recursive/flint-v1.0:free", text="/model-set")
    assert "Model Policy Updated" in asyncio.run(handle_model_set_command(None, ev_set))
    assert "Rollback Executed" in asyncio.run(handle_model_rollback_command(None, ev_owner))


# ---------------------------------------------------------------------------
# 5. manage_models Unknown Pricing & Approval Tokens
# ---------------------------------------------------------------------------

def test_manage_models_approval_gates(isolated_env: Path):
    # Known free model -> succeeds without token
    res_free = json.loads(manage_models(action="set_department_model", target="digital_agency", model_slug="cohere/north-mini-code:free"))
    assert res_free["status"] == "success"

    # Unknown / unlisted model -> must require approval_token (never default to $0.00)
    res_unknown = json.loads(manage_models(action="set_department_model", target="digital_agency", model_slug="unlisted/mystery-expensive-model"))
    assert res_unknown["status"] == "pending_approval"
    token = res_unknown["approval_token"]

    # Token cannot be reused for a different model
    res_mismatch = json.loads(
        manage_models(
            action="set_department_model",
            target="digital_agency",
            model_slug="other/different-model",
            approval_token=token,
        )
    )
    assert res_mismatch["status"] == "error"

    # Token cannot be used after expiry
    manage_models_tool._PENDING_APPROVALS[token]["created_at"] = time.time() - 999.0
    res_expired = json.loads(
        manage_models(
            action="set_department_model",
            target="digital_agency",
            model_slug="unlisted/mystery-expensive-model",
            approval_token=token,
        )
    )
    assert res_expired["status"] == "error"

    # Invalid token rejected
    res_invalid = json.loads(
        manage_models(
            action="set_department_model",
            target="digital_agency",
            model_slug="unlisted/mystery-expensive-model",
            approval_token="BADTOKEN",
        )
    )
    assert res_invalid["status"] == "error"


# ---------------------------------------------------------------------------
# 6-8. CostGuard Zero-Ceiling, Estimation, Reservations & Multi-Process
# ---------------------------------------------------------------------------

def test_cost_guard_zero_ceiling_and_invalid_budgets(isolated_env: Path):
    pol = isolated_env / "model_policy.yaml"
    pol.write_text(yaml.safe_dump({"cost_controls": {"per_task_hard_ceiling_usd": 0.0}}), encoding="utf-8")
    cg = CostGuard(policy_path=pol, db_path=isolated_env / "state.db")
    assert cg.per_task_hard_ceiling == 0.0
    assert cg.check_task_cost(0.0)[0] is True
    assert cg.check_task_cost(0.0001)[0] is False

    # Missing setting uses documented default
    pol.write_text(yaml.safe_dump({"cost_controls": {}}), encoding="utf-8")
    assert cg.per_task_hard_ceiling == 2.50

    # Negative, NaN, inf, bool rejected
    for bad in (-1.0, float("nan"), float("inf"), True):
        pol.write_text(yaml.safe_dump({"cost_controls": {"per_task_hard_ceiling_usd": bad}}), encoding="utf-8")
        with pytest.raises(ValueError):
            _ = cg.per_task_hard_ceiling


def test_cost_guard_estimation_reservation_settlement_and_expiry(isolated_env: Path):
    cg = CostGuard.get_instance()
    # Unknown model rejected by default
    ok_unk, _, _ = cg.estimate_request_cost("unknown/model-x", input_tokens=100, max_output_tokens=100)
    assert ok_unk is False

    # Paid model estimation
    reg = ModelRegistry.get_instance()
    reg._entries["paid/test-model"] = reg._entries["nvidia/nemotron-3-ultra-550b-a55b:free"]
    from hermes_x.registry.model_registry import RegistryEntry
    reg._entries["paid/test-model"] = RegistryEntry(
        id="paid/test-model",
        name="Paid Test",
        family="paid",
        pricing=ModelPricing(prompt_per_million=1.0, completion_per_million=2.0, pricing_known=True, pricing_status="verified_paid"),
    )
    ok_est, est_cost, _ = cg.estimate_request_cost("paid/test-model", input_tokens=500_000, max_output_tokens=250_000)
    assert ok_est is True
    assert est_cost == pytest.approx(1.0)

    # Reserve, settle, and verify idempotent settlement (no double-charge)
    res_ok, res_id, _ = cg.reserve_budget("task-1", "coding", "paid/test-model", 1.0)
    assert res_ok is True
    settle_ok, settled_usd, _ = cg.settle_reservation(res_id, actual_cost_usd=0.25, input_tokens=100_000, output_tokens=75_000)
    assert settle_ok is True and settled_usd == pytest.approx(0.25)
    dup_ok, dup_usd, _ = cg.settle_reservation(res_id, actual_cost_usd=0.25)
    assert dup_ok is True and dup_usd == pytest.approx(0.25)
    assert cg.get_accounting_summary("coding")["actual_monthly_usd"] == pytest.approx(0.25)

    # Idempotent release on failure
    res_ok2, res_id2, _ = cg.reserve_budget("task-2", "coding", "paid/test-model", 1.0)
    assert res_ok2 is True
    assert cg.release_reservation(res_id2, reason="failed:timeout") is True
    assert cg.release_reservation(res_id2, reason="failed:timeout") is True

    # Expiry recovery: expired reservation transitions to UNCERTAIN (prevents double-spend)
    # and can still be settled late
    res_ok3, res_id3, _ = cg.reserve_budget("task-3", "coding", "paid/test-model", 1.0, ttl_seconds=0.05)
    assert res_ok3 is True
    time.sleep(0.1)
    summary = cg.get_accounting_summary("coding")
    assert summary["unresolved_reservations"] == 1
    assert summary["uncertain_reservations"] == 1
    assert summary["failed_settlements"] == 0
    late_ok, late_cost, _ = cg.settle_reservation(res_id3, actual_cost_usd=0.30)
    assert late_ok is True and late_cost == pytest.approx(0.30)
    assert cg.get_accounting_summary("coding")["unresolved_reservations"] == 0


def test_cost_guard_concurrent_threads_cannot_bypass_budget(isolated_env: Path):
    pol = isolated_env / "model_policy.yaml"
    pol.write_text(
        yaml.safe_dump(
            {
                "cost_controls": {
                    "per_task_hard_ceiling_usd": 1.0,
                    "hard_monthly_ceiling_usd": 1.0,
                    "department_monthly_limits": {"coding": 1.0},
                }
            }
        ),
        encoding="utf-8",
    )
    cg = CostGuard(policy_path=pol, db_path=isolated_env / "state.db")
    successes = []
    lock = threading.Lock()

    def worker(idx: int):
        ok, rid, _ = cg.reserve_budget(f"t-{idx}", "coding", "paid/m", 0.40)
        if ok:
            with lock:
                successes.append(rid)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 2
    assert cg.get_accounting_summary("coding")["reserved_monthly_usd"] == pytest.approx(0.80)


def test_cost_guard_multiprocess_reservations(isolated_env: Path):
    pol = isolated_env / "model_policy.yaml"
    pol.write_text(
        yaml.safe_dump(
            {
                "cost_controls": {
                    "per_task_hard_ceiling_usd": 1.0,
                    "hard_monthly_ceiling_usd": 1.0,
                    "department_monthly_limits": {"coding": 1.0},
                }
            }
        ),
        encoding="utf-8",
    )
    db_path = isolated_env / "state.db"
    CostGuard(policy_path=pol, db_path=db_path)

    script = (
        "import sys; from pathlib import Path; "
        "from hermes_x.core.cost_guard import CostGuard; "
        f"cg = CostGuard(policy_path=Path(r'{pol}'), db_path=Path(r'{db_path}')); "
        "ok, _, _ = cg.reserve_budget(sys.argv[1], 'coding', 'paid/m', 0.45); "
        "print('OK' if ok else 'BLOCKED')"
    )
    env = dict(os.environ, PYTHONPATH=str(PROJECT_ROOT), HERMES_X_DISABLE_SITECUSTOMIZE="1")
    procs = [
        subprocess.Popen([sys.executable, "-c", script, f"p-{i}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        for i in range(5)
    ]
    outputs = [p.communicate(timeout=15)[0].strip() for p in procs]
    assert outputs.count("OK") == 2
    assert outputs.count("BLOCKED") == 3


# ---------------------------------------------------------------------------
# 9-10. ProviderHealth & ProviderRouter Failover / Free-Only Protection
# ---------------------------------------------------------------------------

def test_provider_health_and_router_failover(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-mock-12345678")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-mock-12345678")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-dash-mock-12345678")

    ph = ProviderHealth(state_path=isolated_env / "state" / "ph.json")
    assert ph.parse_http_error(401, "bad key")[0] == "auth"
    assert ph.parse_http_error(403, "forbidden") == ("auth_permanent", float("inf"))
    assert ph.parse_http_error(403, "AllocationQuota")[0] == "billing"
    assert ph.parse_http_error(429, "rate limit")[0] == "rate_limit"

    router = ProviderRouter(health=ph)
    c1 = router.get_candidate("nvidia/nemotron-3-ultra-550b-a55b:free")
    assert c1 is not None and c1.provider_name == "openrouter"

    c2 = router.get_next_candidate("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", reason="billing")
    assert c2 is not None and c2.provider_name == "nvidia-direct"
    assert ph.get_status("openrouter") == ProviderStatus.COOLING_DOWN

    # Free-only mode never selects alibaba-direct:qwen-plus (falls back to free qwen-flash or another free provider)
    c_free_fallback = router.get_candidate("alibaba-direct:qwen-plus", allow_paid=False)
    assert c_free_fallback is not None and c_free_fallback.is_free is True and c_free_fallback.model_id != "qwen-plus"
    c_alib_free = router.get_candidate(
        "alibaba-direct:qwen-plus",
        allow_paid=False,
        exclude_providers=["openrouter", "nvidia-direct", "google-direct"],
    )
    assert c_alib_free is not None and c_alib_free.model_id == "qwen-flash" and c_alib_free.is_free is True


# ---------------------------------------------------------------------------
# 11. Mocked Upstream Integration Hooks (runtime_bootstrap)
# ---------------------------------------------------------------------------

def test_runtime_bootstrap_mocked_upstream_cost_lifecycle(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    import hermes_x.core.runtime_bootstrap as rb

    fake_mw = ModuleType("hermes_cli.middleware")
    calls = []

    def orig_exec(request, next_call, **ctx):
        calls.append((request, ctx))
        return {"usage": {"prompt_tokens": 100, "completion_tokens": 50}}

    fake_mw.run_llm_execution_middleware = orig_exec
    fake_cli = ModuleType("hermes_cli")
    fake_cli.middleware = fake_mw

    entry = ModelRegistry.get_model("nvidia/nemotron-3-ultra-550b-a55b:free")
    entry.stale_mode = False
    entry.last_synced_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with patch.dict(sys.modules, {"hermes_cli": fake_cli, "hermes_cli.middleware": fake_mw}):
        rb._install_llm_execution_hook()
        res = fake_mw.run_llm_execution_middleware(
            {"max_tokens": 256},
            lambda r: r,
            provider="openrouter",
            model="nvidia/nemotron-3-ultra-550b-a55b:free",
            department="coding",
            session_id="sess-mock-1",
        )
        assert _extract_token_usage(res) == (100, 50)
        assert len(calls) == 1
        assert CostGuard.get_instance().get_accounting_summary("coding")["unresolved_reservations"] == 0
