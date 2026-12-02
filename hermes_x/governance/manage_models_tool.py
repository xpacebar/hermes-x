"""
Natural language model governance tool for HERMES X orchestrator.

Provides the typed tool `manage_models` allowing the agent to:
  - Inspect multi-model status, active allocations, and fallback health
  - Search and query cataloged models and pricing
  - Update departmental and skill model policy atomically
  - Revert changes via the snapshot rollback stack
  - Report cost telemetry and budget utilization
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("hermes_x.governance.manage_models_tool")

from hermes_x.core.paths import get_hermes_home
from hermes_x.registry.model_registry import ModelRegistry
from hermes_x.registry.policy_engine import PolicyEngine

_PENDING_APPROVALS: Dict[str, Dict[str, Any]] = {}
APPROVAL_EXPIRY_SECONDS = 300.0


def _tool_error(msg: str) -> str:
    return json.dumps({"status": "error", "error": msg})


MANAGE_MODELS_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "query_status",
                "list_models",
                "set_department_model",
                "set_skill_model",
                "set_global_default",
                "rollback",
                "get_costs",
            ],
            "description": (
                "The administrative action to perform: "
                "'query_status' (view active models & fallbacks), "
                "'list_models' (search cataloged models & pricing), "
                "'set_department_model' (update department assignment), "
                "'set_skill_model' (update skill assignment), "
                "'set_global_default' (update company default model), "
                "'rollback' (revert to previous snapshot), "
                "'get_costs' (view department spend telemetry)."
            ),
        },
        "target": {
            "type": "string",
            "description": "Target department or skill name.",
        },
        "model_slug": {
            "type": "string",
            "description": "The target model slug (e.g., 'nvidia/nemotron-3-ultra-550b-a55b:free'). Required for set_* actions.",
        },
        "department": {
            "type": "string",
            "description": "Optional department container when setting a skill model.",
        },
        "reason": {
            "type": "string",
            "description": "Justification for audit logging.",
        },
        "approval_token": {
            "type": "string",
            "description": "Verification token required to commit high-cost models or breaking changes.",
        },
        "category": {
            "type": "string",
            "enum": ["coding", "reasoning", "fast", "multimodal", "cheap"],
            "description": "Optional category filter when listing models.",
        },
        "query": {
            "type": "string",
            "description": "Optional text query when searching models.",
        },
    },
    "required": ["action"],
}


def _clean_expired_approvals() -> None:
    now = time.time()
    expired = [k for k, v in _PENDING_APPROVALS.items() if now - v["created_at"] > APPROVAL_EXPIRY_SECONDS]
    for k in expired:
        _PENDING_APPROVALS.pop(k, None)


def manage_models(
    action: str,
    target: Optional[str] = None,
    model_slug: Optional[str] = None,
    department: Optional[str] = None,
    reason: Optional[str] = None,
    approval_token: Optional[str] = None,
    category: Optional[str] = None,
    query: Optional[str] = None,
    **kwargs,
) -> str:
    """Execute model governance, policy inspection, or assignment update."""
    _clean_expired_approvals()

    action_norm = (action or "").strip().lower()

    if action_norm == "query_status":
        policy = PolicyEngine.get_policy()
        dept_map = policy.get("departments", {})
        defaults = policy.get("defaults", {})

        status_info = {
            "company_primary": defaults.get("company_primary", "nvidia/nemotron-3-ultra-550b-a55b:free"),
            "company_fallback": defaults.get("company_fallback", "nvidia/nemotron-3.5-super-vl:free"),
            "max_turn_cost_usd": defaults.get("max_turn_cost_usd", 2.50),
            "departments": {},
        }
        for d_name, d_cfg in dept_map.items():
            status_info["departments"][d_name] = {
                "primary_model": d_cfg.get("primary_model"),
                "fallback_models": d_cfg.get("fallback_models", []),
                "reasoning_effort": d_cfg.get("reasoning_effort", "standard"),
                "skills_count": len(d_cfg.get("skills", {})),
            }
        return json.dumps({"status": "success", "policy": status_info}, indent=2)

    elif action_norm == "list_models":
        results = ModelRegistry.get_instance().search_models(filter_category=category, query=query, limit=10)
        serialized = []
        for m in results:
            serialized.append({
                "id": m.id,
                "family": m.family,
                "context_window": m.context_window,
                "prompt_price_per_m": m.pricing.prompt_per_million,
                "completion_price_per_m": m.pricing.completion_per_million,
                "reasoning": m.reported_capabilities.reasoning,
                "vision": m.reported_capabilities.vision,
                "tools": m.reported_capabilities.tool_calling,
            })
        return json.dumps({
            "status": "success",
            "count": len(serialized),
            "models": serialized,
        }, indent=2)

    elif action_norm in {"set_department_model", "set_skill_model", "set_global_default"}:
        if not model_slug:
            return _tool_error("model_slug is required for setting model policy.")

        slug_clean = model_slug.strip()
        model_meta = ModelRegistry.get_model(slug_clean)

        requires_approval = False
        approval_reason = ""
        cc = (PolicyEngine.get_policy().get("cost_controls", {}) or {})
        require_all_paid = bool(cc.get("require_approval_for_all_paid", True))

        if model_meta is None:
            requires_approval = True
            approval_reason = f"Model '{slug_clean}' is unlisted/unknown in ModelRegistry and its pricing cannot be verified."
            p_in, p_out = 0.0, 0.0
        else:
            p_in = model_meta.pricing.prompt_per_million
            p_out = model_meta.pricing.completion_per_million
            if not getattr(model_meta.pricing, "pricing_known", True) or getattr(model_meta.pricing, "pricing_status", "") == "unknown":
                requires_approval = True
                approval_reason = f"Model '{slug_clean}' has unknown pricing status."
            elif p_in > 0.0 or p_out > 0.0:
                if require_all_paid or p_in >= 3.0 or p_out >= 15.0:
                    requires_approval = True
                    approval_reason = f"Model '{slug_clean}' is a paid model (${p_in:.2f}/M in, ${p_out:.2f}/M out)."

        if approval_token:
            stored = _PENDING_APPROVALS.get(approval_token)
            if not stored:
                return _tool_error(f"Invalid or expired approval_token: {approval_token}")
            if (
                stored.get("action") != action_norm
                or stored.get("model_slug") != slug_clean
                or stored.get("target") != target
                or stored.get("department") != department
            ):
                return _tool_error(
                    f"Approval token '{approval_token}' does not match the requested action, target, or model '{slug_clean}'."
                )
            _PENDING_APPROVALS.pop(approval_token, None)
        elif requires_approval:
            token = secrets.token_hex(4).upper()
            _PENDING_APPROVALS[token] = {
                "action": action_norm,
                "target": target,
                "model_slug": slug_clean,
                "department": department,
                "created_at": time.time(),
            }
            return json.dumps({
                "status": "pending_approval",
                "message": (
                    f"{approval_reason} To prevent accidental budget overruns, confirmation is required. "
                    f"Provide approval_token='{token}' to finalize."
                ),
                "approval_token": token,
                "model": slug_clean,
                "pricing": {
                    "prompt_per_m": p_in,
                    "completion_per_m": p_out,
                    "pricing_known": bool(model_meta and getattr(model_meta.pricing, "pricing_known", True)),
                },
            }, indent=2)

        if action_norm == "set_department_model":
            if not target:
                return _tool_error("target department is required for set_department_model.")
            snap_id = PolicyEngine.set_department_model(
                department=target,
                primary_model=slug_clean,
                updated_by=f"agent_tool:{reason or 'orchestrator_decision'}",
            )
            return json.dumps({
                "status": "success",
                "scope": "department",
                "department": target,
                "new_model": slug_clean,
                "snapshot": snap_id,
                "message": f"Department '{target}' primary model set to '{slug_clean}'.",
            }, indent=2)

        elif action_norm == "set_skill_model":
            if not target:
                return _tool_error("target skill name is required for set_skill_model.")
            snap_id = PolicyEngine.set_skill_model(
                skill=target,
                model=slug_clean,
                department=department,
                updated_by=f"agent_tool:{reason or 'orchestrator_decision'}",
            )
            return json.dumps({
                "status": "success",
                "scope": "skill",
                "skill": target,
                "department": department or "general",
                "new_model": slug_clean,
                "snapshot": snap_id,
                "message": f"Skill '{target}' model set to '{slug_clean}'.",
            }, indent=2)

        elif action_norm == "set_global_default":
            snap_id = PolicyEngine.set_global_default_model(
                model=slug_clean,
                updated_by=f"agent_tool:{reason or 'orchestrator_decision'}",
            )
            return json.dumps({
                "status": "success",
                "scope": "global",
                "new_model": slug_clean,
                "snapshot": snap_id,
                "message": f"Root default model updated to '{slug_clean}'.",
            }, indent=2)

    elif action_norm == "rollback":
        success, msg = PolicyEngine.rollback()
        if not success:
            return _tool_error(f"Rollback failed: {msg}")
        return json.dumps({"status": "success", "message": msg}, indent=2)

    elif action_norm == "get_costs":
        import sqlite3
        db_path = get_hermes_home() / "state.db"
        if not db_path.exists():
            return json.dumps({"status": "success", "message": "No telemetry recorded yet.", "records": []})
        try:
            conn = sqlite3.connect(str(db_path))
            c = conn.cursor()
            c.execute(
                """
                SELECT task, model, SUM(api_call_count), SUM(input_tokens), SUM(output_tokens), SUM(estimated_cost_usd)
                FROM session_model_usage
                GROUP BY task, model
                ORDER BY SUM(estimated_cost_usd) DESC
                LIMIT 10
                """
            )
            rows = c.fetchall()
            conn.close()
            records = [
                {
                    "task": r[0] or "unattributed",
                    "model": r[1],
                    "calls": r[2],
                    "input_tokens": r[3],
                    "output_tokens": r[4],
                    "cost_usd": round(r[5] or 0.0, 4),
                }
                for r in rows
            ]
            total_spend = sum(r["cost_usd"] for r in records)
            return json.dumps({
                "status": "success",
                "total_spend_usd": round(total_spend, 4),
                "records": records,
            }, indent=2)
        except Exception as exc:
            return _tool_error(f"Failed querying telemetry: {exc}")

    return _tool_error(f"Unknown action '{action}'. Valid actions: query_status, list_models, set_department_model, set_skill_model, set_global_default, rollback, get_costs.")


# Attempt to self-register into Hermes tool registry if available
try:
    from tools.registry import registry
    registry.register(
        name="manage_models",
        toolset="model_governance",
        schema=MANAGE_MODELS_SCHEMA,
        handler=manage_models,
        emoji="🎛️",
        description="Inspect and manage HERMES X model routing policy, department allocations, pricing, and rollbacks.",
    )
except Exception:
    pass

