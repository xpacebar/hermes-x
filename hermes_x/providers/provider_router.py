"""
Cross-Provider Failover Router for HERMES X.

Deterministic multi-tier failover routing across:
  Priority 1 — OpenRouter (free-tier quota, shared across all agents)
  Priority 2 — NVIDIA Direct (official build.nvidia.com NIM endpoints, independent quota)
  Priority 3 — Google Gemini Direct (gemini-3.5-flash-lite / gemini-2.5-flash, independent free quota)
  Priority 4 — Alibaba DashScope International (qwen-flash / qwen-plus, independent quota)
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Sequence

from hermes_x.providers.candidates import (
    ALIBABA_DIRECT_CANDIDATES,
    GOOGLE_DIRECT_CANDIDATES,
    NVIDIA_DIRECT_CANDIDATES,
    OPENROUTER_CANDIDATES,
    PROVIDER_FAILOVER_REASONS,
    ProviderCandidate,
    is_provider_failover_reason,
)
from hermes_x.providers.provider_health import ProviderHealth, ProviderStatus
from hermes_x.registry.model_registry import ModelRegistry

logger = logging.getLogger("hermes_x.providers.provider_router")


class ProviderRouter:
    """
    Deterministic cross-provider failover router for HERMES X.
    """

    _instance: Optional["ProviderRouter"] = None

    def __init__(self, health: Optional[ProviderHealth] = None):
        self._health = health or ProviderHealth.get_instance()

    @classmethod
    def get_instance(cls) -> "ProviderRouter":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None

    @staticmethod
    def is_provider_failover_reason(reason: str) -> bool:
        """Return True if reason warrants switching providers."""
        return is_provider_failover_reason(reason)

    def get_candidate(
        self,
        preferred_model: Optional[str] = None,
        department: Optional[str] = None,
        require_vision: bool = False,
        require_tools: bool = True,
        exclude_providers: Optional[Sequence[str]] = None,
        allow_paid: bool = False,
    ) -> Optional[ProviderCandidate]:
        """
        Return the best available provider+model candidate.

        Priority:
          1. OpenRouter (if healthy, key configured, and free quota not exhausted)
          2. NVIDIA Direct (if healthy and key configured)
          3. Google Direct (if healthy and key configured)
          4. Alibaba Direct (if healthy and key configured)
        """
        excluded = set(exclude_providers or [])
        model_slug = preferred_model or "nvidia/nemotron-3-ultra-550b-a55b:free"

        compound_provider, compound_model = ModelRegistry.parse_compound_model_id(model_slug)
        if compound_provider:
            candidate = self._build_candidate_for_provider(
                compound_provider, compound_model, require_vision=require_vision
            )
            if candidate and candidate.provider_name not in excluded:
                if not allow_paid and not candidate.is_free:
                    logger.info(
                        "Skipping paid/unknown-cost candidate '%s:%s' under free-only policy.",
                        candidate.provider_name, candidate.model_id,
                    )
                elif candidate.is_usable() and self._health.is_available(candidate.provider_name, model=candidate.model_id):
                    return candidate

        # --- Priority 1: OpenRouter ---
        if "openrouter" not in excluded:
            is_free_requested = ":free" in model_slug or model_slug == "openrouter/free"
            is_free_exhausted = self._health.is_free_quota_exhausted("openrouter")

            if not allow_paid and not is_free_requested:
                logger.info(
                    "Skipping OpenRouter non-free model '%s' under free-only policy.",
                    model_slug,
                )
            elif is_free_requested and is_free_exhausted:
                logger.info(
                    "OpenRouter free quota is exhausted. Skipping OpenRouter free models and routing to direct providers."
                )
            else:
                or_model = model_slug
                if require_vision and ":free" in or_model and "super-vl" not in or_model:
                    or_model = "nvidia/nemotron-3.5-super-vl:free"

                or_candidate = ProviderCandidate(
                    provider_name="openrouter",
                    model_id=or_model,
                    base_url="https://openrouter.ai/api/v1",
                    key_env="OPENROUTER_API_KEY",
                    is_free=is_free_requested,
                    priority=1,
                    supports_tools=True,
                    supports_vision=require_vision or ("vl" in or_model or "vision" in or_model),
                )
                if or_candidate.is_usable() and self._health.is_available("openrouter", model=or_candidate.model_id):
                    return or_candidate
                elif not or_candidate.is_usable():
                    logger.warning("OpenRouter skipped: OPENROUTER_API_KEY not configured or too short.")
                else:
                    logger.info(
                        "OpenRouter in cooldown (%.0fs remaining). Trying direct providers.",
                        self._health.seconds_until_available("openrouter"),
                    )

        # --- Priority 2, 3, 4: Direct providers ---
        direct_providers = ["nvidia-direct", "google-direct", "alibaba-direct"]
        healthy_providers = self._health.available_providers(direct_providers)

        for prov_name in healthy_providers:
            if prov_name in excluded:
                continue

            candidate = self._resolve_best_model_for_provider(
                prov_name,
                preferred_model=model_slug,
                department=department,
                require_vision=require_vision,
                require_tools=require_tools,
                allow_paid=allow_paid,
            )
            if not candidate:
                continue

            if not candidate.is_usable():
                logger.warning("Provider '%s' skipped: %s not configured.", candidate.provider_name, candidate.key_env)
                continue

            if not self._health.is_available(candidate.provider_name, model=candidate.model_id):
                logger.info(
                    "Provider '%s' (model %s) in cooldown (%.0fs remaining). Skipping.",
                    candidate.provider_name,
                    candidate.model_id,
                    self._health.seconds_until_available(candidate.provider_name),
                )
                continue

            return candidate

        logger.error(
            "ALL providers unavailable! department=%s, excluded=%s. "
            "HERMES X cannot process requests until a provider recovers.",
            department or "n/a", list(excluded),
        )
        return None

    def get_next_candidate(
        self,
        failed_provider: str,
        preferred_model: Optional[str] = None,
        department: Optional[str] = None,
        reason: Optional[str] = None,
        retry_after: Optional[float] = None,
        require_vision: bool = False,
        exclude_providers: Optional[Sequence[str]] = None,
        allow_paid: bool = False,
    ) -> Optional[ProviderCandidate]:
        """
        Record a failure on failed_provider and return the next eligible candidate.
        """
        excluded = set(exclude_providers or [])
        failed_clean = (failed_provider or "").strip().lower()

        fail_reason = reason or "unknown"
        self._health.record_failure(
            failed_clean,
            reason=fail_reason,
            retry_after_seconds=retry_after,
            model=preferred_model,
        )

        if failed_clean == "openrouter":
            is_free = preferred_model and (":free" in preferred_model or preferred_model == "openrouter/free")
            if is_free or fail_reason in {"billing", "rate_limit", "upstream_rate_limit"}:
                self._health.mark_free_quota_exhausted("openrouter", duration_seconds=3600.0)

        excluded.add(failed_clean)

        return self.get_candidate(
            preferred_model=preferred_model,
            department=department,
            require_vision=require_vision,
            exclude_providers=list(excluded),
            allow_paid=allow_paid,
        )

    def _resolve_best_model_for_provider(
        self,
        provider_name: str,
        preferred_model: Optional[str] = None,
        department: Optional[str] = None,
        require_vision: bool = False,
        require_tools: bool = True,
        allow_paid: bool = False,
    ) -> Optional[ProviderCandidate]:
        """Resolve capability-compatible model for target direct provider."""
        dept = (department or "").lower()
        pref = (preferred_model or "").lower()

        if provider_name == "nvidia-direct":
            if require_vision or "super-vl" in pref or dept in {"content_studio", "media"}:
                cand = NVIDIA_DIRECT_CANDIDATES[1]
            elif "code" in pref or dept in {"coding_and_qa", "quality_assurance", "coding"}:
                cand = NVIDIA_DIRECT_CANDIDATES[2]
            else:
                cand = NVIDIA_DIRECT_CANDIDATES[0]
            is_verified_free = self._is_verified_free(cand.provider_name, cand.model_id)
            if not allow_paid and not is_verified_free:
                return None
            return cand

        elif provider_name == "google-direct":
            cand = GOOGLE_DIRECT_CANDIDATES[1] if (require_vision or "super-vl" in pref or dept in {"content_studio", "media"}) else GOOGLE_DIRECT_CANDIDATES[0]
            is_verified_free = self._is_verified_free(cand.provider_name, cand.model_id)
            if not allow_paid and not is_verified_free:
                return None
            return cand

        elif provider_name == "alibaba-direct":
            cand = ALIBABA_DIRECT_CANDIDATES[0]
            is_verified_free = self._is_verified_free(cand.provider_name, cand.model_id)
            if not allow_paid and not (cand.is_free and is_verified_free):
                return None
            return cand

        return None

    @staticmethod
    def _is_verified_free(provider_name: str, model_id: str) -> bool:
        """Return True only if ModelRegistry has fresh, verified $0.00 pricing for this model."""
        entry = ModelRegistry.get_model(f"{provider_name}:{model_id}") or ModelRegistry.get_model(model_id)
        if entry is None:
            return False
        if getattr(entry, "stale_mode", False):
            return False
        p = entry.pricing
        return (
            bool(getattr(p, "pricing_known", False))
            and getattr(p, "pricing_status", "") == "verified_free"
            and float(p.prompt_per_million) == 0.0
            and float(p.completion_per_million) == 0.0
        )

    def _build_candidate_for_provider(
        self,
        provider_name: str,
        model_id: str,
        require_vision: bool = False,
    ) -> Optional[ProviderCandidate]:
        """Construct candidate given a provider name and native model id."""
        norm_prov = provider_name.strip().lower()
        if norm_prov == "openrouter":
            return ProviderCandidate(
                provider_name="openrouter",
                model_id=model_id,
                base_url="https://openrouter.ai/api/v1",
                key_env="OPENROUTER_API_KEY",
                is_free=self._is_verified_free("openrouter", model_id),
                priority=1,
            )
        elif norm_prov in {"nvidia-direct", "nvidia"}:
            clean_id = model_id.replace(":free", "")
            return ProviderCandidate(
                provider_name="nvidia-direct",
                model_id=clean_id,
                base_url="https://integrate.api.nvidia.com/v1",
                key_env="NVIDIA_API_KEY",
                is_free=self._is_verified_free("nvidia-direct", clean_id),
                priority=2,
                supports_tools=True,
                supports_vision=require_vision or "vl" in clean_id,
            )
        elif norm_prov in {"google-direct", "google", "gemini"}:
            clean_id = model_id.replace("google/", "").replace("models/", "")
            return ProviderCandidate(
                provider_name="google-direct",
                model_id=clean_id,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                key_env="GOOGLE_API_KEY",
                is_free=self._is_verified_free("google-direct", clean_id),
                priority=3,
                supports_tools=True,
                supports_vision=True,
            )
        elif norm_prov in {"alibaba-direct", "alibaba", "dashscope"}:
            clean_id = model_id.replace("qwen/", "").replace("alibaba/", "")
            return ProviderCandidate(
                provider_name="alibaba-direct",
                model_id=clean_id,
                base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                key_env="DASHSCOPE_API_KEY",
                is_free=self._is_verified_free("alibaba-direct", clean_id),
                priority=4,
                supports_tools=True,
                supports_vision=False,
            )
        return None

    def all_providers_exhausted(self) -> bool:
        """Return True if no configured provider is currently usable."""
        candidates = ["openrouter", "nvidia-direct", "google-direct", "alibaba-direct"]
        for p in candidates:
            if self._health.is_available(p):
                env_key = {
                    "openrouter": "OPENROUTER_API_KEY",
                    "nvidia-direct": "NVIDIA_API_KEY",
                    "google-direct": "GOOGLE_API_KEY",
                    "alibaba-direct": "DASHSCOPE_API_KEY",
                }.get(p, "")
                if os.environ.get(env_key):
                    return False
        return True

    def get_status_report(self) -> Dict[str, Any]:
        """Return structured health and routing telemetry for all 4 providers."""
        providers = ["openrouter", "nvidia-direct", "google-direct", "alibaba-direct"]
        report: Dict[str, Any] = {}
        for p in providers:
            metrics = self._health.get_metrics(p)
            report[p] = {
                "available": self._health.is_available(p),
                "status": self._health.get_status(p).value,
                "seconds_until_available": self._health.seconds_until_available(p),
                "rpm": metrics.get("rpm", 0),
                "rpd": metrics.get("rpd", 0),
                "consecutive_failures": metrics.get("consecutive_failures", 0),
                "last_error_reason": metrics.get("last_error_reason", ""),
                "free_quota_exhausted": metrics.get("free_quota_exhausted", False),
            }
        return report

    def format_status_message(self) -> str:
        """User-friendly status summary for Telegram/CLI when providers are degraded or exhausted."""
        report = self.get_status_report()
        lines = ["📡 **HERMES X Multi-Provider Routing Status:**\n"]
        icons = {
            "healthy": "✅",
            "cooling_down": "⏳",
            "degraded": "⚠️",
            "permanent_failure": "❌",
        }
        for name, data in report.items():
            status = data["status"]
            icon = icons.get(status, "ℹ️")
            cooldown = data["seconds_until_available"]
            cd_str = f" ({cooldown:.0f}s cooldown)" if cooldown > 0 else ""
            free_str = " [Free Quota Exhausted]" if data.get("free_quota_exhausted") else ""
            lines.append(f"{icon} **{name}**: {status.upper()}{cd_str}{free_str}")

        return "\n".join(lines)

