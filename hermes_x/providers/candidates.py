"""
Provider candidates, endpoint definitions, and error classifications for HERMES X.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional

# ---------------------------------------------------------------------------
# Error reasons that trigger provider-level failover (not just model retry)
# ---------------------------------------------------------------------------
PROVIDER_FAILOVER_REASONS = frozenset({
    "billing",
    "auth",
    "auth_permanent",
    "rate_limit",
    "upstream_rate_limit",
    "model_not_found",
    "provider_policy_blocked",
    "access_restricted",
})


def is_provider_failover_reason(reason: str) -> bool:
    """Return True if reason warrants switching providers."""
    return reason in PROVIDER_FAILOVER_REASONS


@dataclass(frozen=True)
class ProviderCandidate:
    """A resolved provider + model selection ready for the API client."""
    provider_name: str         # e.g. "openrouter", "nvidia-direct", "google-direct", "alibaba-direct"
    model_id: str              # Native model identifier for this provider
    base_url: str              # API endpoint URL
    key_env: str               # Name of the env var containing the API key
    is_free: bool = True       # Whether this is a free-tier endpoint
    priority: int = 1          # Lower = higher priority
    supports_tools: bool = True
    supports_vision: bool = False

    @property
    def api_key(self) -> Optional[str]:
        """Return API key from env, or None if not configured."""
        return os.environ.get(self.key_env) or None

    def is_usable(self) -> bool:
        """Return True if the API key env var is set and non-empty."""
        key = self.api_key
        return bool(key and len(key) >= 8)


# ---------------------------------------------------------------------------
# Provider Catalogues
# ---------------------------------------------------------------------------

OPENROUTER_CANDIDATES: List[ProviderCandidate] = [
    ProviderCandidate(
        provider_name="openrouter",
        model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
        base_url="https://openrouter.ai/api/v1",
        key_env="OPENROUTER_API_KEY",
        is_free=True,
        priority=1,
        supports_tools=True,
        supports_vision=False,
    ),
    ProviderCandidate(
        provider_name="openrouter",
        model_id="nvidia/nemotron-3.5-super-vl:free",
        base_url="https://openrouter.ai/api/v1",
        key_env="OPENROUTER_API_KEY",
        is_free=True,
        priority=1,
        supports_tools=True,
        supports_vision=True,
    ),
    ProviderCandidate(
        provider_name="openrouter",
        model_id="cohere/north-mini-code:free",
        base_url="https://openrouter.ai/api/v1",
        key_env="OPENROUTER_API_KEY",
        is_free=True,
        priority=1,
        supports_tools=True,
        supports_vision=False,
    ),
    ProviderCandidate(
        provider_name="openrouter",
        model_id="recursive/flint-v1.0:free",
        base_url="https://openrouter.ai/api/v1",
        key_env="OPENROUTER_API_KEY",
        is_free=True,
        priority=1,
        supports_tools=True,
        supports_vision=False,
    ),
]

NVIDIA_DIRECT_CANDIDATES: List[ProviderCandidate] = [
    ProviderCandidate(
        provider_name="nvidia-direct",
        model_id="nvidia/nemotron-3-ultra-550b-a55b",
        base_url="https://integrate.api.nvidia.com/v1",
        key_env="NVIDIA_API_KEY",
        is_free=True,
        priority=2,
        supports_tools=True,
        supports_vision=False,
    ),
    ProviderCandidate(
        provider_name="nvidia-direct",
        model_id="nvidia/nemotron-3.5-super-vl-120b-a12b",
        base_url="https://integrate.api.nvidia.com/v1",
        key_env="NVIDIA_API_KEY",
        is_free=True,
        priority=2,
        supports_tools=True,
        supports_vision=True,
    ),
    ProviderCandidate(
        provider_name="nvidia-direct",
        model_id="mistralai/codestral-22b-instruct-v0.1",
        base_url="https://integrate.api.nvidia.com/v1",
        key_env="NVIDIA_API_KEY",
        is_free=True,
        priority=2,
        supports_tools=True,
        supports_vision=False,
    ),
    ProviderCandidate(
        provider_name="nvidia-direct",
        model_id="nvidia/llama-3.1-nemotron-70b-instruct",
        base_url="https://integrate.api.nvidia.com/v1",
        key_env="NVIDIA_API_KEY",
        is_free=True,
        priority=2,
        supports_tools=True,
        supports_vision=False,
    ),
]

GOOGLE_DIRECT_CANDIDATES: List[ProviderCandidate] = [
    ProviderCandidate(
        provider_name="google-direct",
        model_id="gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        key_env="GOOGLE_API_KEY",
        is_free=True,
        priority=3,
        supports_tools=True,
        supports_vision=True,
    ),
    ProviderCandidate(
        provider_name="google-direct",
        model_id="gemini-2.5-flash",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        key_env="GOOGLE_API_KEY",
        is_free=True,
        priority=3,
        supports_tools=True,
        supports_vision=True,
    ),
]

ALIBABA_DIRECT_CANDIDATES: List[ProviderCandidate] = [
    ProviderCandidate(
        provider_name="alibaba-direct",
        model_id="qwen-flash",
        base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        key_env="DASHSCOPE_API_KEY",
        is_free=True,
        priority=4,
        supports_tools=True,
        supports_vision=False,
    ),
    ProviderCandidate(
        provider_name="alibaba-direct",
        model_id="qwen-plus",
        base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        key_env="DASHSCOPE_API_KEY",
        is_free=False,
        priority=4,
        supports_tools=True,
        supports_vision=False,
    ),
]

DIRECT_PROVIDER_CATALOGUE: List[ProviderCandidate] = (
    NVIDIA_DIRECT_CANDIDATES + GOOGLE_DIRECT_CANDIDATES + ALIBABA_DIRECT_CANDIDATES
)

