#!/usr/bin/env python3
"""
HERMES X — Environment & Architectural Integrity Verification Script
Checks package integrity, policy syntax, candidate registry, and security rules.
"""

import sys
import os
import json
from pathlib import Path

def main():
    workspace_root = Path(__file__).resolve().parent.parent
    if str(workspace_root) not in sys.path:
        sys.path.insert(0, str(workspace_root))

    print("=================================================================")
    print("             HERMES X — INTEGRITY VERIFICATION SUITE             ")
    print("=================================================================")
    print(f"Workspace Root: {workspace_root}")
    print()

    passed_checks = 0
    total_checks = 0

    def check(name: str, condition: bool, details: str = ""):
        nonlocal passed_checks, total_checks
        total_checks += 1
        status = "PASS" if condition else "FAIL"
        print(f"[{status}] {name}")
        if details:
            print(f"       -> {details}")
        if condition:
            passed_checks += 1
        return condition

    # 1. Package Structure Integrity
    print("\n--- 1. Package Structure Verification ---")
    check("hermes_x package root", (workspace_root / "hermes_x" / "__init__.py").exists())
    check("hermes_x.core", (workspace_root / "hermes_x" / "core" / "runtime_bootstrap.py").exists())
    check("hermes_x.providers", (workspace_root / "hermes_x" / "providers" / "provider_router.py").exists())
    check("hermes_x.registry", (workspace_root / "hermes_x" / "registry" / "model_registry.py").exists())
    check("hermes_x.governance", (workspace_root / "hermes_x" / "governance" / "model_commands.py").exists())

    # 2. Configuration & Policy Templates
    print("\n--- 2. Configuration & Policy Templates ---")
    config_tpl = workspace_root / "config" / "config.template.yaml"
    policy_tpl = workspace_root / "config" / "model_policy.template.yaml"
    check("config.template.yaml exists", config_tpl.exists())
    check("model_policy.template.yaml exists", policy_tpl.exists())

    if policy_tpl.exists():
        try:
            import yaml
            p_data = yaml.safe_load(policy_tpl.read_text(encoding="utf-8"))
            check("model_policy YAML parsing", isinstance(p_data, dict) and "departments" in p_data,
                  f"Departments defined: {list(p_data.get('departments', {}).keys())}")
        except Exception as e:
            check("model_policy YAML parsing", False, str(e))

    # 3. Model Registry Inventory
    print("\n--- 3. Static & Dynamic Registries ---")
    free_inv = workspace_root / "hermes_x" / "registry" / "data" / "free_models_inventory.json"
    dyn_reg = workspace_root / "hermes_x" / "registry" / "data" / "dynamic_model_registry.json"
    check("free_models_inventory.json exists", free_inv.exists())
    check("dynamic_model_registry.json exists", dyn_reg.exists())

    if dyn_reg.exists():
        try:
            with open(dyn_reg, "r", encoding="utf-8") as f:
                d_data = json.load(f)
            models_map = d_data.get("models", d_data) if isinstance(d_data, dict) else d_data
            check("dynamic_model_registry parsing", len(models_map) > 0, f"{len(models_map)} cached models loaded")
        except Exception as e:
            check("dynamic_model_registry parsing", False, str(e))

    # 4. Security & Sanitization Check
    print("\n--- 4. Security & Sanitization Check ---")
    # Verify no raw .db or .sqlite files exist in repository root or config
    dirty_db_files = list(workspace_root.glob("*.db")) + list(workspace_root.glob("hermes_home/*.db"))
    check("Zero SQLite databases in distribution", len(dirty_db_files) == 0,
          f"Found: {[f.name for f in dirty_db_files]}" if dirty_db_files else "Clean")

    dirty_env_files = [f for f in workspace_root.glob(".env*") if f.name != ".env.example"]
    check("Zero live .env files in distribution", len(dirty_env_files) == 0,
          f"Found: {[f.name for f in dirty_env_files]}" if dirty_env_files else "Clean")

    # 5. Core Module Imports
    print("\n--- 5. Core Module Imports Check ---")
    try:
        from hermes_x.providers.provider_router import ProviderRouter
        from hermes_x.providers.provider_health import ProviderHealth
        from hermes_x.registry.model_registry import ModelRegistry
        from hermes_x.registry.policy_engine import PolicyEngine
        from hermes_x.core.cost_guard import CostGuard
        check("HERMES X core imports", True, "Successfully imported router, health, registry, policy, costguard")
    except Exception as e:
        check("HERMES X core imports", False, str(e))

    print("\n=================================================================")
    print(f"Summary: {passed_checks}/{total_checks} checks passed.")
    print("=================================================================")
    return 0 if passed_checks == total_checks else 1

if __name__ == "__main__":
    sys.exit(main())

