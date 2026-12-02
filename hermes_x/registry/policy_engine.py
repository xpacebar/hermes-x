"""
Policy Engine for HERMES X Model Management.
Implements the 8-tier deterministic precedence cascade, atomic updates, and rollback stack.
"""

from __future__ import annotations

import copy
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from hermes_x.core.paths import get_hermes_home
from hermes_x.registry.model_registry import ModelRegistry

logger = logging.getLogger("hermes_x.registry.policy_engine")


class PolicyResolutionResult:
    def __init__(
        self,
        model: str,
        tier: int,
        tier_name: str,
        provider: str = "openrouter",
        fallback_chain: Optional[List[str]] = None,
        reasoning_effort: Optional[str] = None,
        timeout_seconds: int = 120,
    ):
        self.model = model
        self.tier = tier
        self.tier_name = tier_name
        self.provider = provider
        self.fallback_chain = fallback_chain or []
        self.reasoning_effort = reasoning_effort
        self.timeout_seconds = timeout_seconds

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model,
            "tier": self.tier,
            "tier_name": self.tier_name,
            "provider": self.provider,
            "fallback_chain": self.fallback_chain,
            "reasoning_effort": self.reasoning_effort,
            "timeout_seconds": self.timeout_seconds,
        }

    def __iter__(self):
        yield self.model
        yield self.tier_name

    def __getitem__(self, index):
        return (self.model, self.tier_name)[index]


class PolicyEngine:
    """Manages model_policy.yaml, deterministic 8-tier resolution, atomic updates, and rollback."""

    _instance: Optional[PolicyEngine] = None

    def __init__(self, policy_path: Optional[Path] = None, registry: Optional[ModelRegistry] = None):
        self.hermes_home = get_hermes_home()
        self.policy_path = policy_path or (self.hermes_home / "model_policy.yaml")
        self.backup_dir = self.hermes_home / "backups" / "policies"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.registry = registry or ModelRegistry.get_instance()
        self._policy: Dict[str, Any] = {}
        self.load_policy()

    @classmethod
    def get_instance(cls) -> PolicyEngine:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None

    def load_policy(self) -> Dict[str, Any]:
        """Load and parse model_policy.yaml with safe fallbacks."""
        if not self.policy_path.exists():
            logger.warning("Policy file %s not found; creating default policy.", self.policy_path)
            self._create_default_policy()

        try:
            with open(self.policy_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            self._policy = data
            return self._policy
        except Exception as e:
            logger.error("Failed to parse model_policy.yaml: %s", e)
            return self._policy or {}

    def _create_default_policy(self) -> None:
        """Create minimal default policy if missing."""
        default_policy = {
            "version": 1,
            "policy_mode": "policy-based",
            "last_updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "updated_by": "engine_default",
            "defaults": {
                "company_primary": "nvidia/nemotron-3-ultra-550b-a55b:free",
                "company_fallback": "nvidia/nemotron-3.5-super-vl:free",
                "max_turn_cost_usd": 2.50,
            },
            "departments": {
                "orchestrator": {"primary_model": "nvidia/nemotron-3-ultra-550b-a55b:free"},
                "general": {"primary_model": "recursive/flint-v1.0:free"},
                "research": {"primary_model": "nvidia/nemotron-3.5-super-vl:free"},
                "coding": {"primary_model": "cohere/north-mini-code:free"},
            },
        }
        try:
            self.policy_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.policy_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(default_policy, f)
            self._policy = default_policy
        except Exception as e:
            logger.debug("Could not write default policy file: %s", e)
            self._policy = default_policy

    def resolve_model(
        self_or_cls,
        department: Optional[str] = None,
        skill: Optional[str] = None,
        task_override: Optional[str] = None,
        project_override: Optional[str] = None,
        workflow_override: Optional[str] = None,
        role: Optional[str] = None,
        once_model: Optional[str] = None,
        require_tools: bool = True,
    ) -> PolicyResolutionResult:
        """
        Evaluate the 8-tier deterministic precedence cascade:
          Tier 1: once_model (session one-turn override)
          Tier 2: task_override (kanban / execution task)
          Tier 3: project_override (client / project mapping)
          Tier 4: workflow_override (template)
          Tier 5: skill assignment in department
          Tier 6: role / personality default
          Tier 7: department default
          Tier 8: company root default
        """
        self = self_or_cls.get_instance() if isinstance(self_or_cls, type) else self_or_cls
        self.load_policy()
        dept_norm = (department or "orchestrator").strip().lower()
        skill_norm = (skill or "").strip().lower()
        dept_cfg = self._policy.get("departments", {}).get(dept_norm, {})
        dept_fallbacks = dept_cfg.get("fallback_models") or [self._policy.get("defaults", {}).get("company_fallback", "openai/gpt-4o")]
        reasoning = dept_cfg.get("reasoning_effort")
        timeout = int(dept_cfg.get("timeout_seconds", 120))

        if once_model:
            return PolicyResolutionResult(
                model=once_model,
                tier=1,
                tier_name="Tier 1: One-Time Override",
                fallback_chain=dept_fallbacks,
                reasoning_effort=reasoning,
                timeout_seconds=timeout,
            )

        if task_override:
            return PolicyResolutionResult(
                model=task_override,
                tier=2,
                tier_name="Tier 2: Task-Specific Override",
                fallback_chain=dept_fallbacks,
                reasoning_effort=reasoning,
                timeout_seconds=timeout,
            )

        if project_override:
            return PolicyResolutionResult(
                model=project_override,
                tier=3,
                tier_name="Tier 3: Project Override",
                fallback_chain=dept_fallbacks,
                reasoning_effort=reasoning,
                timeout_seconds=timeout,
            )

        if workflow_override:
            return PolicyResolutionResult(
                model=workflow_override,
                tier=4,
                tier_name="Tier 4: Workflow Override",
                fallback_chain=dept_fallbacks,
                reasoning_effort=reasoning,
                timeout_seconds=timeout,
            )

        if skill_norm and "skills" in dept_cfg:
            skill_cfg = dept_cfg["skills"].get(skill_norm)
            if skill_cfg:
                if isinstance(skill_cfg, dict) and skill_cfg.get("model"):
                    return PolicyResolutionResult(
                        model=skill_cfg["model"],
                        tier=5,
                        tier_name=f"Tier 5: Skill Default ({dept_norm}.{skill_norm})",
                        fallback_chain=dept_fallbacks,
                        reasoning_effort=skill_cfg.get("reasoning_effort", reasoning),
                        timeout_seconds=timeout,
                    )
                elif isinstance(skill_cfg, str):
                    return PolicyResolutionResult(
                        model=skill_cfg,
                        tier=5,
                        tier_name=f"Tier 5: Skill Default ({dept_norm}.{skill_norm})",
                        fallback_chain=dept_fallbacks,
                        reasoning_effort=reasoning,
                        timeout_seconds=timeout,
                    )

        if role and role.strip().lower() in self._policy.get("roles", {}):
            role_model = self._policy["roles"][role.strip().lower()].get("model")
            if role_model:
                return PolicyResolutionResult(
                    model=role_model,
                    tier=6,
                    tier_name=f"Tier 6: Role Default ({role})",
                    fallback_chain=dept_fallbacks,
                    reasoning_effort=reasoning,
                    timeout_seconds=timeout,
                )

        if dept_cfg.get("primary_model"):
            return PolicyResolutionResult(
                model=dept_cfg["primary_model"],
                tier=7,
                tier_name=f"Tier 7: Department Default ({dept_norm})",
                fallback_chain=dept_fallbacks,
                reasoning_effort=reasoning,
                timeout_seconds=timeout,
            )

        company_model = self._policy.get("defaults", {}).get("company_primary", "nvidia/nemotron-3-ultra-550b-a55b:free")
        return PolicyResolutionResult(
            model=company_model,
            tier=8,
            tier_name="Tier 8: Company Root Default",
            fallback_chain=dept_fallbacks,
            reasoning_effort=reasoning,
            timeout_seconds=timeout,
        )

    def update_department_model(
        self,
        department: str,
        primary_model: str,
        fallback_models: Optional[List[str]] = None,
        updated_by: str = "telegram_owner",
    ) -> bool:
        """Atomically update a department's primary and fallback models with backup snapshot."""
        self.load_policy()
        dept_norm = department.strip().lower()
        if "departments" not in self._policy:
            self._policy["departments"] = {}
        if dept_norm not in self._policy["departments"]:
            self._policy["departments"][dept_norm] = {}

        self._snapshot_backup(reason=f"update_dept_{dept_norm}")

        self._policy["departments"][dept_norm]["primary_model"] = primary_model
        if fallback_models is not None:
            self._policy["departments"][dept_norm]["fallback_models"] = fallback_models
        self._policy["version"] = int(self._policy.get("version", 1)) + 1
        self._policy["last_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._policy["updated_by"] = updated_by

        return self._save_policy()

    def update_skill_model(
        self,
        department: str,
        skill: str,
        model: str,
        updated_by: str = "telegram_owner",
    ) -> bool:
        """Atomically update a specific skill's model assignment with backup snapshot."""
        self.load_policy()
        dept_norm = department.strip().lower()
        skill_norm = skill.strip().lower()
        if "departments" not in self._policy:
            self._policy["departments"] = {}
        if dept_norm not in self._policy["departments"]:
            self._policy["departments"][dept_norm] = {}
        if "skills" not in self._policy["departments"][dept_norm]:
            self._policy["departments"][dept_norm]["skills"] = {}

        self._snapshot_backup(reason=f"update_skill_{dept_norm}_{skill_norm}")

        self._policy["departments"][dept_norm]["skills"][skill_norm] = {"model": model}
        self._policy["version"] = int(self._policy.get("version", 1)) + 1
        self._policy["last_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._policy["updated_by"] = updated_by

        return self._save_policy()

    def _snapshot_backup(self, reason: str = "") -> None:
        """Create a versioned backup snapshot of model_policy.yaml."""
        if not self.policy_path.exists():
            return
        version = self._policy.get("version", 1)
        ts = time.strftime("%Y%m%d_%H%M%S")
        suffix = f"_{reason}" if reason else ""
        backup_file = self.backup_dir / f"policy_v{version}_{ts}{suffix}.yaml"
        try:
            shutil.copy2(self.policy_path, backup_file)
            backups = sorted(self.backup_dir.glob("policy_v*.yaml"), key=lambda p: p.stat().st_mtime)
            if len(backups) > 50:
                for old in backups[:-50]:
                    old.unlink()
        except Exception as e:
            logger.warning("Failed to snapshot policy backup: %s", e)

    @classmethod
    def rollback(cls) -> Tuple[bool, str]:
        """Roll back to the most recent backup snapshot."""
        inst = cls.get_instance()
        backups = sorted(inst.backup_dir.glob("policy_v*.yaml"), key=lambda p: p.stat().st_mtime)
        if not backups:
            return False, "No historical policy backups found."

        latest_backup = backups[-1]
        try:
            current_ts = time.strftime("%Y%m%d_%H%M%S")
            shutil.copy2(inst.policy_path, inst.backup_dir / f"pre_rollback_{current_ts}.yaml")
            shutil.copy2(latest_backup, inst.policy_path)
            inst.load_policy()
            latest_backup.unlink()
            return True, f"Successfully rolled back to snapshot {latest_backup.name}."
        except Exception as e:
            return False, f"Rollback failed: {e}"

    def _save_policy(self) -> bool:
        """Atomically write policy to disk."""
        temp_file = self.policy_path.with_suffix(".tmp")
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                yaml.safe_dump(self._policy, f, default_flow_style=False, sort_keys=False)
            temp_file.replace(self.policy_path)
            return True
        except Exception as e:
            logger.error("Failed to write model_policy.yaml: %s", e)
            if temp_file.exists():
                temp_file.unlink()
            return False

    @classmethod
    def get_policy(cls) -> Dict[str, Any]:
        return cls.get_instance().load_policy()

    @classmethod
    def set_department_model(
        cls,
        department: str,
        primary_model: str,
        fallback_models: Optional[List[str]] = None,
        updated_by: str = "telegram_owner",
    ) -> str:
        inst = cls.get_instance()
        inst.update_department_model(department, primary_model, fallback_models, updated_by)
        return f"v{inst._policy.get('version', 1)}"

    @classmethod
    def set_skill_model(
        cls,
        skill: str,
        model: str,
        department: Optional[str] = None,
        updated_by: str = "telegram_owner",
    ) -> str:
        inst = cls.get_instance()
        dept = department or "general"
        inst.update_skill_model(dept, skill, model, updated_by)
        return f"v{inst._policy.get('version', 1)}"

    @classmethod
    def set_global_default_model(cls, model: str, updated_by: str = "telegram_owner") -> str:
        inst = cls.get_instance()
        inst.load_policy()
        inst._snapshot_backup(reason="update_global_default")
        if "defaults" not in inst._policy:
            inst._policy["defaults"] = {}
        inst._policy["defaults"]["company_primary"] = model
        inst._policy["version"] = int(inst._policy.get("version", 1)) + 1
        inst._policy["last_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        inst._policy["updated_by"] = updated_by
        inst._save_policy()
        return f"v{inst._policy.get('version', 1)}"

    @classmethod
    def resolve(cls, **kwargs) -> PolicyResolutionResult:
        return cls.get_instance().resolve_model(**kwargs)

