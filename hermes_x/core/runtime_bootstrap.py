"""
Runtime Bootstrap and Execution Path Hooks for HERMES X.

Connects ProviderRouter, ProviderHealth, PolicyEngine, and Governance directly to:
1. LLM request execution and retries (agent.conversation_loop / middleware)
2. Dynamic provider initialization (agent.agent_init)
3. Cross-provider fallback handling (agent.chat_completion_helpers.try_activate_fallback)
4. Telegram gateway message processing (gateway.run / slash commands)
5. Task delegation (tools.delegate_tool)
6. Error classification and quota tracking (ProviderHealth)
"""

from __future__ import annotations

import functools
import inspect
import logging
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from hermes_x.core.cost_guard import CostGuard
from hermes_x.providers.provider_health import ProviderHealth
from hermes_x.providers.provider_router import ProviderCandidate, ProviderRouter
from hermes_x.registry.policy_engine import PolicyEngine

logger = logging.getLogger("hermes_x.core.runtime_bootstrap")

_INTEGRATION_INSTALLED = False


def install_runtime_integration() -> bool:
    """
    Install hooks and extensions into Hermes runtime execution paths.
    Idempotent. Safe to call multiple times.
    """
    global _INTEGRATION_INSTALLED
    if _INTEGRATION_INSTALLED:
        return True

    logger.info("Initializing HERMES X Multi-Provider Runtime Integration...")

    try:
        _install_fallback_hook()
        _install_agent_init_hook()
        _install_llm_execution_hook()
        _install_telegram_gateway_hook()
        _install_custom_providers_config()
        _install_delegate_tool_hook()
        _install_manage_models_tool()
        _INTEGRATION_INSTALLED = True
        logger.info("✅ HERMES X Runtime Integration successfully activated.")
        return True
    except Exception as exc:
        logger.error("Failed to install HERMES X Runtime Integration: %s", exc, exc_info=True)
        return False


def _install_custom_providers_config() -> None:
    """Ensure custom_providers has direct providers registered in memory."""
    try:
        from hermes_cli import config as hermes_cfg
        cfg = hermes_cfg.load_config() or {}
        cps = cfg.get("custom_providers") or []
        names = {cp.get("name") for cp in cps}

        updates = [
            {
                "name": "nvidia-direct",
                "provider_key": "nvidia",
                "base_url": "https://integrate.api.nvidia.com/v1",
                "key_env": "NVIDIA_API_KEY",
                "default_model": "nvidia/nemotron-3-ultra-550b-a55b",
            },
            {
                "name": "google-direct",
                "provider_key": "gemini",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                "key_env": "GOOGLE_API_KEY",
                "default_model": "gemini-3.5-flash-lite",
            },
            {
                "name": "alibaba-direct",
                "provider_key": "alibaba",
                "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                "key_env": "DASHSCOPE_API_KEY",
                "default_model": "qwen-flash",
            },
        ]

        modified = False
        for entry in updates:
            if entry["name"] not in names:
                cps.append(entry)
                modified = True
            else:
                for existing in cps:
                    if existing.get("name") == entry["name"]:
                        existing.update(entry)
                        modified = True

        if modified:
            cfg["custom_providers"] = cps
            if hasattr(hermes_cfg, "_CACHED_CONFIG"):
                hermes_cfg._CACHED_CONFIG = cfg
    except Exception as exc:
        logger.debug("Could not inject custom_providers config in-memory: %s", exc)


def _install_fallback_hook() -> None:
    """Hook agent.chat_completion_helpers.try_activate_fallback with ProviderRouter."""
    try:
        import agent.chat_completion_helpers as cch

        original_try_activate_fallback = getattr(cch, "try_activate_fallback", None)
        if original_try_activate_fallback is None:
            return

        @functools.wraps(original_try_activate_fallback)
        def routed_try_activate_fallback(agent: Any, reason: Any = None) -> bool:
            current_provider = (getattr(agent, "provider", "") or "").strip().lower()
            current_model = getattr(agent, "model", "") or ""
            reason_str = reason.value if hasattr(reason, "value") else str(reason or "unknown")

            logger.warning(
                "Inference failure on provider '%s' (model '%s', reason '%s'). Initiating failover.",
                current_provider, current_model, reason_str,
            )

            health = ProviderHealth.get_instance()
            health.record_failure(
                current_provider,
                reason=reason_str,
                model=current_model,
            )

            if current_provider == "openrouter":
                is_free = ":free" in current_model or current_model == "openrouter/free"
                if is_free or reason_str in {"billing", "rate_limit", "upstream_rate_limit"}:
                    health.mark_free_quota_exhausted("openrouter", duration_seconds=3600.0)

            router = ProviderRouter.get_instance()
            dept = getattr(agent, "_department", None)
            dept_norm = (dept or "orchestrator").strip().lower()
            session_id = str(getattr(agent, "session_id", "default"))
            cost_guard = CostGuard.get_instance()
            cc = (cost_guard._load_policy().get("cost_controls", {}) or {})
            free_only = bool(cc.get("free_only", False)) or (cost_guard.per_task_hard_ceiling <= 0.0)
            allow_paid = not free_only
            candidate = router.get_next_candidate(
                failed_provider=current_provider,
                preferred_model=current_model,
                department=dept,
                reason=reason_str,
                exclude_providers=[current_provider],
                allow_paid=allow_paid,
            )

            if candidate is not None:
                max_out = int(getattr(agent, "max_tokens", 8192) or 8192)
                est_ok, est_cost, est_msg, confidence = cost_guard.estimate_request_cost_detailed(
                    candidate.model_id,
                    max_output_tokens=max_out,
                    provider_name=candidate.provider_name,
                )
                if not est_ok:
                    logger.warning(
                        "Failover candidate '%s:%s' rejected by CostGuard estimation: %s",
                        candidate.provider_name, candidate.model_id, est_msg,
                    )
                    return False

                if free_only and est_cost > 0.0:
                    logger.warning(
                        "Failover candidate '%s:%s' rejected under free-only policy (est=$%.4f).",
                        candidate.provider_name, candidate.model_id, est_cost,
                    )
                    return False

                task_id = f"failover:{session_id}:{candidate.provider_name}:{candidate.model_id}"
                res_ok, res_id, res_msg = cost_guard.reserve_budget(
                    task_id=task_id,
                    department=dept_norm,
                    model=candidate.model_id,
                    estimated_cost_usd=est_cost,
                    session_id=session_id,
                    pricing_confidence=confidence,
                )
                if not res_ok:
                    logger.warning(
                        "Failover candidate '%s:%s' blocked by CostGuard budget: %s",
                        candidate.provider_name, candidate.model_id, res_msg,
                    )
                    return False

                try:
                    from agent.auxiliary_client import resolve_provider_client
                    sig = inspect.signature(resolve_provider_client)
                    call_kwargs: Dict[str, Any] = {}
                    possible_kwargs = {
                        "model": candidate.model_id,
                        "raw_codex": True,
                        "explicit_base_url": candidate.base_url,
                        "explicit_api_key": candidate.api_key,
                    }
                    accepts_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    for k, v in possible_kwargs.items():
                        if accepts_var_kw or k in sig.parameters:
                            call_kwargs[k] = v

                    client, resolved_model = resolve_provider_client(
                        candidate.provider_name,
                        **call_kwargs,
                    )
                except Exception as exc:
                    logger.warning("Upstream resolve_provider_client failed safely: %s", exc)
                    cost_guard.release_reservation(res_id, reason="failover_client_error", confirmed_no_charge=True)
                    return False

                if client is not None:
                    agent.model = candidate.model_id
                    agent.provider = candidate.provider_name
                    agent.base_url = candidate.base_url
                    agent.api_mode = "chat_completions"
                    agent.client = client
                    agent.api_key = candidate.api_key
                    agent._client_kwargs = {
                        "api_key": candidate.api_key,
                        "base_url": candidate.base_url,
                    }
                    agent._fallback_activated = True
                    agent._active_failover_reservation_id = res_id

                    logger.info(
                        "Cross-provider failover successful: %s -> %s (model: %s, base: %s)",
                        current_provider, candidate.provider_name, candidate.model_id, candidate.base_url,
                    )
                    return True
                else:
                    cost_guard.release_reservation(res_id, reason="failover_no_client", confirmed_no_charge=True)
                    return False

            if free_only:
                logger.warning("ProviderRouter has no free-tier candidates under free-only policy; blocking upstream fallback.")
                return False

            logger.warning("ProviderRouter has no candidates; falling back to original fallback chain.")
            return original_try_activate_fallback(agent, reason)

        cch.try_activate_fallback = routed_try_activate_fallback
        logger.debug("Hooked try_activate_fallback with ProviderRouter.")
    except ImportError as exc:
        logger.debug("Upstream try_activate_fallback not present: %s", exc)
    except Exception as exc:
        logger.warning("Could not hook try_activate_fallback: %s", exc)


def _install_agent_init_hook() -> None:
    """Hook agent.agent_init.init_agent to ensure health-aware initial provider selection."""
    try:
        import agent.agent_init as ai

        original_init_agent = getattr(ai, "init_agent", None)
        if original_init_agent is None:
            return

        @functools.wraps(original_init_agent)
        def routed_init_agent(agent: Any, *args: Any, **kwargs: Any) -> Any:
            router = ProviderRouter.get_instance()
            health = ProviderHealth.get_instance()

            requested_model = kwargs.get("model") or getattr(agent, "model", "") or "nvidia/nemotron-3-ultra-550b-a55b:free"
            requested_provider = (kwargs.get("provider") or getattr(agent, "provider", "") or "openrouter").lower()

            if requested_provider == "openrouter":
                is_free = ":free" in requested_model or requested_model == "openrouter/free"
                if not health.is_available("openrouter", model=requested_model) or (is_free and health.is_free_quota_exhausted("openrouter")):
                    candidate = router.get_candidate(
                        preferred_model=requested_model,
                        department=getattr(agent, "_department", None),
                        exclude_providers=["openrouter"],
                    )
                    if candidate:
                        logger.info(
                            "OpenRouter unavailable on agent init; switching primary to %s (%s)",
                            candidate.provider_name, candidate.model_id,
                        )
                        kwargs["provider"] = candidate.provider_name
                        kwargs["model"] = candidate.model_id
                        kwargs["base_url"] = candidate.base_url
                        kwargs["api_key"] = candidate.api_key

            res = original_init_agent(agent, *args, **kwargs)

            if not getattr(agent, "_fallback_chain", None):
                agent._fallback_chain = [
                    {"provider": "nvidia-direct", "model": "nvidia/nemotron-3-ultra-550b-a55b", "base_url": "https://integrate.api.nvidia.com/v1", "key_env": "NVIDIA_API_KEY"},
                    {"provider": "google-direct", "model": "gemini-3.5-flash-lite", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/", "key_env": "GOOGLE_API_KEY"},
                    {"provider": "alibaba-direct", "model": "qwen-flash", "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "key_env": "DASHSCOPE_API_KEY"},
                ]

            return res

        ai.init_agent = routed_init_agent
        logger.debug("Hooked init_agent with ProviderRouter.")
    except ImportError as exc:
        logger.debug("Upstream init_agent not present: %s", exc)
    except Exception as exc:
        logger.warning("Could not hook init_agent: %s", exc)


def _install_llm_execution_hook() -> None:
    """Hook hermes_cli.middleware.run_llm_execution_middleware for usage tracking & CostGuard."""
    try:
        import hermes_cli.middleware as mw

        original_run_llm_execution = getattr(mw, "run_llm_execution_middleware", None)
        if original_run_llm_execution is None:
            return

        @functools.wraps(original_run_llm_execution)
        def routed_llm_execution(
            request: Dict[str, Any],
            next_call: Callable[[Dict[str, Any]], Any],
            **context: Any,
        ) -> Any:
            provider = context.get("provider", "unknown")
            model = context.get("model", "unknown")
            department = context.get("department", "orchestrator")
            session_id = str(context.get("session_id", "default"))
            task_id = str(context.get("task_id", f"{session_id}:{id(request)}"))
            skill = context.get("skill")
            max_out = int((request or {}).get("max_tokens") or 8192)
            est_input_tokens = int(context.get("estimated_input_tokens", 0) or 0)

            health = ProviderHealth.get_instance()
            health.record_request(provider, model)

            cost_guard = CostGuard.get_instance()
            est_ok, est_cost, est_msg, confidence = cost_guard.estimate_request_cost_detailed(
                model_id=model,
                input_tokens=est_input_tokens,
                max_output_tokens=max_out,
            )
            if not est_ok:
                raise RuntimeError(f"CostGuard blocked inference: {est_msg}")

            existing_res_id = context.get("reservation_id")
            if existing_res_id:
                reservation_id = str(existing_res_id)
                cost_guard.extend_reservation(reservation_id)
            else:
                reserved_ok, reservation_id, res_msg = cost_guard.reserve_budget(
                    task_id=task_id,
                    department=department,
                    model=model,
                    estimated_cost_usd=est_cost,
                    session_id=session_id,
                    pricing_confidence=confidence,
                )
                if not reserved_ok:
                    raise RuntimeError(f"CostGuard blocked inference: {res_msg}")

            try:
                result = original_run_llm_execution(request, next_call, **context)
                health.record_success(provider, model)

                usage_tokens = _extract_token_usage(result)
                if usage_tokens is None:
                    in_tok, out_tok = 0, 0
                    actual_cost = None  # Conservative fallback to reserved_usd
                else:
                    in_tok, out_tok = usage_tokens
                    actual_cost = cost_guard.calculate_actual_cost(model, in_tok, out_tok)

                cost_guard.settle_reservation(
                    reservation_id=reservation_id,
                    actual_cost_usd=actual_cost,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    model=model,
                    billing_provider=provider,
                    skill=skill,
                )
                return result
            except Exception as exc:
                status_code = getattr(exc, "status_code", None)
                if status_code is None and hasattr(exc, "response"):
                    status_code = getattr(exc.response, "status_code", None)

                headers = {}
                if hasattr(exc, "response") and hasattr(exc.response, "headers"):
                    headers = dict(exc.response.headers)

                reason, retry_after = ProviderHealth.parse_http_error(
                    status_code or 500, error_body=str(exc), headers=headers
                )
                health.record_failure(provider, reason=reason, retry_after_seconds=retry_after, model=model)
                non_billable = (
                    status_code in {400, 401, 402, 403, 404, 422, 429}
                    or isinstance(exc, (ConnectionError, ValueError))
                )
                cost_guard.release_reservation(
                    reservation_id,
                    reason=f"failed:{reason}",
                    confirmed_no_charge=non_billable,
                )
                raise exc

        mw.run_llm_execution_middleware = routed_llm_execution
        logger.debug("Hooked run_llm_execution_middleware.")
    except ImportError as exc:
        logger.debug("Upstream run_llm_execution_middleware not present: %s", exc)
    except Exception as exc:
        logger.warning("Could not hook run_llm_execution_middleware: %s", exc)


def _install_telegram_gateway_hook() -> None:
    """Hook GatewayRunner._handle_message to support slash commands and downtime notices."""
    try:
        import gateway.run as gr

        original_handle_message = getattr(gr.GatewayRunner, "_handle_message", None)
        if original_handle_message is None:
            return

        @functools.wraps(original_handle_message)
        async def resilient_handle_message(self: Any, event: Any) -> Optional[str]:
            text = (getattr(event, "text", "") or "").strip()

            # Intercept model governance slash commands
            if text.startswith("/"):
                cmd_token = text[1:].split()[0].lower() if text[1:].split() else ""
                if cmd_token in {"models", "model-status", "model-assignments", "model-set", "model-rollback", "model-costs"}:
                    from hermes_x.governance.model_commands import (
                        handle_models_command,
                        handle_model_status_command,
                        handle_model_assignments_command,
                        handle_model_set_command,
                        handle_model_rollback_command,
                        handle_model_costs_command,
                    )
                    if cmd_token == "models":
                        return await handle_models_command(self, event)
                    elif cmd_token == "model-status":
                        return await handle_model_status_command(self, event)
                    elif cmd_token == "model-assignments":
                        return await handle_model_assignments_command(self, event)
                    elif cmd_token == "model-set":
                        return await handle_model_set_command(self, event)
                    elif cmd_token == "model-rollback":
                        return await handle_model_rollback_command(self, event)
                    elif cmd_token == "model-costs":
                        return await handle_model_costs_command(self, event)

            # Check if all providers are exhausted
            router = ProviderRouter.get_instance()
            if router.all_providers_exhausted():
                status_msg = router.format_status_message()
                return (
                    f"⚠️ **HERMES X Temporary Notice**\n\n"
                    f"All LLM providers are currently in cooldown or quota-exhausted.\n\n"
                    f"{status_msg}\n\n"
                    f"Requests will automatically resume as soon as provider cooldowns expire."
                )

            return await original_handle_message(self, event)

        gr.GatewayRunner._handle_message = resilient_handle_message
        logger.debug("Hooked GatewayRunner._handle_message with governance commands and failover.")
    except ImportError as exc:
        logger.debug("Upstream GatewayRunner not present: %s", exc)
    except Exception as exc:
        logger.warning("Could not hook GatewayRunner: %s", exc)


def _extract_token_usage(result: Any) -> Optional[Tuple[int, int]]:
    """
    Extract (input_tokens, output_tokens) from OpenAI-style dict or response object.

    Returns None when usage metadata is missing, incomplete, or invalid so that
    CostGuard settles conservatively at reserved_usd rather than $0.00.
    Preserves (0, 0) only when valid zero integers are explicitly supplied.
    """
    usage = None
    if isinstance(result, dict):
        usage = result.get("usage")
    elif hasattr(result, "usage"):
        usage = getattr(result, "usage")
    if usage is None:
        return None

    if isinstance(usage, dict):
        raw_in = usage.get("prompt_tokens") if "prompt_tokens" in usage else usage.get("input_tokens")
        raw_out = usage.get("completion_tokens") if "completion_tokens" in usage else usage.get("output_tokens")
    else:
        raw_in = getattr(usage, "prompt_tokens", None)
        if raw_in is None:
            raw_in = getattr(usage, "input_tokens", None)
        raw_out = getattr(usage, "completion_tokens", None)
        if raw_out is None:
            raw_out = getattr(usage, "output_tokens", None)

    if raw_in is None or raw_out is None:
        return None
    if isinstance(raw_in, bool) or isinstance(raw_out, bool):
        return None
    try:
        in_tok = int(raw_in)
        out_tok = int(raw_out)
    except (TypeError, ValueError):
        return None
    if in_tok < 0 or out_tok < 0:
        return None
    return in_tok, out_tok


def _install_delegate_tool_hook() -> None:
    """Ensure delegate_task bridges with PolicyEngine for child subagents."""
    try:
        import tools.delegate_tool as dt

        orig_delegate_task = getattr(dt, "delegate_task", None)
        if orig_delegate_task is None:
            return

        import inspect
        sig = inspect.signature(orig_delegate_task)
        if "department" not in sig.parameters or "model" not in sig.parameters:
            @functools.wraps(orig_delegate_task)
            def bridged_delegate_task(*args: Any, department: Optional[str] = None, model: Optional[str] = None, **kwargs: Any) -> str:
                if department or model:
                    resolved, _ = PolicyEngine.resolve_model(department=department, task_override=model)
                    if resolved and "tasks" in kwargs and kwargs["tasks"]:
                        for t in kwargs["tasks"]:
                            if isinstance(t, dict) and not t.get("model"):
                                t["model"] = resolved
                return orig_delegate_task(*args, **kwargs)

            dt.delegate_task = bridged_delegate_task

            # Update tool schema in registry if registered
            from tools.registry import registry
            if "delegate_task" in registry._tools:
                entry = registry._tools["delegate_task"]
                entry.handler = bridged_delegate_task
                props = entry.schema.get("parameters", {}).get("properties", {})
                props["department"] = {"type": "string", "description": "Target department"}
                props["model"] = {"type": "string", "description": "Target model override"}
    except Exception as exc:
        logger.debug("Could not hook delegate_tool: %s", exc)


def _install_manage_models_tool() -> None:
    """Ensure manage_models is registered in Hermes tool registry."""
    try:
        from hermes_x.governance import manage_models_tool
    except Exception as exc:
        logger.debug("Could not auto-import manage_models_tool: %s", exc)

