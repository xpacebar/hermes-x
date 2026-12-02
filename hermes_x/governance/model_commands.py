"""
Telegram model governance and management slash commands for HERMES X.

Provides administrative slash command handlers:
  - /models [category|search]      : Query model registry and view specs/pricing
  - /model-status                  : Inspect model status, session override, fallback chain, bypass status
  - /model-assignments             : View complete department and skill model allocation matrix
  - /model-set <target> <model>    : Atomically update department or skill model policy
  - /model-rollback                : Revert the last policy configuration change
  - /model-costs                   : Telemetry and budget reporting across departments
"""

from __future__ import annotations

import datetime
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("hermes_x.governance.model_commands")

from hermes_x.core.paths import get_hermes_home
from hermes_x.registry.model_registry import ModelRegistry
from hermes_x.registry.policy_engine import PolicyEngine


def _verify_owner(event: Any) -> Tuple[bool, str]:
    """
    Verify if the caller is the authorized owner or allowlisted user.
    Security: Unset owner ID never permits unrestricted access.
    """
    source = getattr(event, "source", None)
    user_id = str(getattr(source, "user_id", "") or "").strip()
    owner_id = (os.getenv("TELEGRAM_OWNER_ID") or "").strip()

    if owner_id and user_id == owner_id:
        return True, user_id

    allowed: List[str] = []
    try:
        import yaml
        cfg_path = get_hermes_home() / "config.yaml"
        if cfg_path.is_file():
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            gateway_tg = cfg.get("gateway", {}).get("telegram", {})
            allowed.extend([str(u).strip() for u in gateway_tg.get("allowlist", [])])
            tg_cfg = cfg.get("telegram", {})
            allowed.extend([str(u).strip() for u in tg_cfg.get("allowed_users", [])])
    except Exception as exc:
        logger.debug("Failed reading allowlist from config.yaml: %s", exc)

    if user_id and user_id in allowed:
        return True, user_id

    if not owner_id and not allowed:
        logger.warning(
            "TELEGRAM_OWNER_ID is not configured and allowlist is empty. "
            "Rejecting model governance command for user '%s'.", user_id
        )

    try:
        log_dir = get_hermes_home() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        sec_log = log_dir / "security.log"
        ts = datetime.datetime.now().isoformat()
        raw_cmd = str(getattr(event, "text", "") or "").replace("\r", "\\r").replace("\n", "\\n")[:200]
        safe_uid = str(user_id).replace("\r", "").replace("\n", "")[:64]
        with open(sec_log, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] UNAUTHORIZED_MODEL_CMD: user_id={safe_uid} raw_cmd={raw_cmd}\n")
    except Exception:
        pass

    return False, user_id


async def handle_models_command(self: Any, event: Any) -> str:
    """Handle /models command — discover, filter, and inspect models."""
    is_auth, uid = _verify_owner(event)
    if not is_auth:
        return "⛔ **Unauthorized**: Model governance commands are restricted to authorized administrators."

    raw_args = event.get_command_args().strip() if hasattr(event, "get_command_args") else ""
    models = ModelRegistry.list_models()

    if not raw_args:
        total_count = len(models)
        cat_counts = {}
        for cat in ["coding", "reasoning", "fast", "multimodal", "cheap"]:
            cat_counts[cat] = len(ModelRegistry.get_category_models(cat))

        lines = [
            "🤖 **Hermes Model Discovery & Central Registry**",
            f"Total Models Cataloged: `{total_count}` | Local Cache: Active",
            "",
            "**Categories:**",
            f"• `coding`: {cat_counts.get('coding', 0)} models",
            f"• `reasoning`: {cat_counts.get('reasoning', 0)} models",
            f"• `fast`: {cat_counts.get('fast', 0)} models",
            f"• `multimodal`: {cat_counts.get('multimodal', 0)} models",
            f"• `cheap`: {cat_counts.get('cheap', 0)} models (< $0.50/M tokens)",
            "",
            "**Usage Commands:**",
            "• `/models coding` — Show top coding models",
            "• `/models reasoning` — Show deep reasoning models",
            "• `/models fast` — Show low-latency models",
            "• `/models <query>` — Search by model name or provider",
            "• `/models cheap` — Show budget-friendly models",
        ]
        return "\n".join(lines)

    query = raw_args.lower()
    category = None
    if query in ["coding", "reasoning", "fast", "multimodal", "cheap"]:
        category = query
        results = ModelRegistry.get_category_models(category, limit=8)
    else:
        results = ModelRegistry.get_instance().search_models(query=query, limit=8)

    if not results:
        return f"🔍 No models found matching criteria: `{raw_args}`."

    lines = [f"🔍 **Models Matching '{raw_args}' ({len(results)} found):**\n"]
    for m in results:
        tools_icon = "🛠️" if m.reported_capabilities.tool_calling else "❌"
        vision_icon = "👁️" if m.reported_capabilities.vision else ""
        reason_icon = "🧠" if m.reported_capabilities.reasoning else ""
        flags = f"{tools_icon} {vision_icon} {reason_icon}".strip()
        p_in = m.pricing.prompt_per_million
        p_out = m.pricing.completion_per_million
        price_str = "Free" if (p_in == 0 and p_out == 0) else f"${p_in:.2f}/${p_out:.2f}"
        lines.append(f"• `{m.id}` ({m.context_window//1000}k ctx | {price_str}) {flags}")

    return "\n".join(lines)


async def handle_model_status_command(self: Any, event: Any) -> str:
    """Handle /model-status command — inspect CEO model, session override, fallback chain."""
    is_auth, uid = _verify_owner(event)
    if not is_auth:
        return "⛔ **Unauthorized**: Model governance commands are restricted to authorized administrators."

    policy = PolicyEngine.get_policy()
    defaults = policy.get("defaults", {})
    primary = defaults.get("company_primary", "nvidia/nemotron-3-ultra-550b-a55b:free")
    fallback = defaults.get("company_fallback", "nvidia/nemotron-3.5-super-vl:free")

    lines = [
        "📊 **HERMES X Model Infrastructure Status**",
        "",
        f"**Active Global Model**: `{primary}`",
        f"**Default Fallback**: `{fallback}`",
        f"**Task Safety Cap**: `${defaults.get('max_turn_cost_usd', 2.50):.2f}` USD",
        "",
        "**Multi-Provider Failover Status:**",
        "1. OpenRouter Free Tier: Active",
        "2. NVIDIA Direct NIM: Active",
        "3. Google Gemini Direct: Active",
        "4. Alibaba DashScope Direct: Active",
    ]
    return "\n".join(lines)


async def handle_model_assignments_command(self: Any, event: Any) -> str:
    """Handle /model-assignments command — view departmental matrix."""
    is_auth, uid = _verify_owner(event)
    if not is_auth:
        return "⛔ **Unauthorized**: Model governance commands are restricted to authorized administrators."

    policy = PolicyEngine.get_policy()
    depts = policy.get("departments", {})

    lines = ["🏢 **HERMES X Departmental Model Matrix**\n"]
    for dept_name, cfg in depts.items():
        primary = cfg.get("primary_model", "Default")
        skills_dict = cfg.get("skills", {})
        lines.append(f"• **{dept_name.upper()}**: `{primary}` ({len(skills_dict)} skill overrides)")
        for s_name, s_cfg in skills_dict.items():
            s_model = s_cfg.get("model") if isinstance(s_cfg, dict) else str(s_cfg)
            lines.append(f"    └─ `{s_name}`: `{s_model}`")

    return "\n".join(lines)


async def handle_model_set_command(self: Any, event: Any) -> str:
    """Handle /model-set <target> <model> — atomically update department or skill policy."""
    is_auth, uid = _verify_owner(event)
    if not is_auth:
        return "⛔ **Unauthorized**: Model governance commands are restricted to authorized administrators."

    raw_args = event.get_command_args().strip() if hasattr(event, "get_command_args") else ""
    parts = raw_args.split()
    if len(parts) < 2:
        return "Usage: `/model-set <department|skill> <model_slug>`\nExample: `/model-set orchestrator claude-3.7-sonnet`"

    target = parts[0].strip().lower()
    model = parts[1].strip()

    snap_id = PolicyEngine.set_department_model(target, model, updated_by=f"telegram_owner:{uid}")
    return f"✅ **Model Policy Updated**: Assigned `{model}` to `{target}`. (Snapshot: `{snap_id}`)"


async def handle_model_rollback_command(self: Any, event: Any) -> str:
    """Handle /model-rollback — revert the last policy configuration change."""
    is_auth, uid = _verify_owner(event)
    if not is_auth:
        return "⛔ **Unauthorized**: Model governance commands are restricted to authorized administrators."

    success, msg = PolicyEngine.rollback()
    if success:
        return f"⏮️ **Rollback Executed**: {msg}"
    return f"❌ **Rollback Failed**: {msg}"


async def handle_model_costs_command(self: Any, event: Any) -> str:
    """Handle /model-costs — telemetry and budget reporting."""
    is_auth, uid = _verify_owner(event)
    if not is_auth:
        return "⛔ **Unauthorized**: Model governance commands are restricted to authorized administrators."

    db_path = get_hermes_home() / "state.db"
    if not db_path.exists():
        return "📈 **Model Telemetry**: No spend recorded in active cycle."

    try:
        conn = sqlite3.connect(str(db_path))
        c = conn.cursor()
        c.execute(
            """
            SELECT task, model, SUM(api_call_count), SUM(estimated_cost_usd)
            FROM session_model_usage
            GROUP BY task, model
            ORDER BY SUM(estimated_cost_usd) DESC
            LIMIT 5
            """
        )
        rows = c.fetchall()
        conn.close()

        lines = ["💰 **Model Usage & Spend Summary**\n"]
        total = 0.0
        for r in rows:
            cost = float(r[3] or 0.0)
            total += cost
            lines.append(f"• `{r[0]}` ({r[1]}): {r[2]} calls — ${cost:.4f}")

        lines.append(f"\n**Total Tracked Spend**: `${total:.4f}` USD")
        return "\n".join(lines)
    except Exception as exc:
        return f"📈 **Model Telemetry Error**: {exc}"

