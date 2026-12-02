"""
Dynamic Model Registry for HERMES X.
Synchronizes with OpenRouter's live catalog, tracks direct provider endpoints,
and maintains verified capability profiles.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from hermes_x.core.paths import get_hermes_home

logger = logging.getLogger("hermes_x.registry.model_registry")

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
REGISTRY_CACHE_VERSION = "2.0.0"
DEFAULT_CACHE_TTL_SECONDS = 86400.0  # 24 hours


@dataclass
class ModelPricing:
    prompt_per_million: float = 0.0
    completion_per_million: float = 0.0
    request_fee: float = 0.0
    currency: str = "USD"
    pricing_known: bool = True
    pricing_status: str = "verified_free"  # "verified_free" | "verified_paid" | "unknown"


@dataclass
class ModelCapabilities:
    tool_calling: bool = True
    structured_outputs: bool = True
    reasoning: bool = False
    vision: bool = False
    last_verified_at: Optional[str] = None


@dataclass
class RegistryEntry:
    id: str
    name: str
    family: str
    provider_source: str = "openrouter"
    context_window: int = 128000
    max_output_tokens: int = 8192
    pricing: ModelPricing = field(default_factory=ModelPricing)
    reported_capabilities: ModelCapabilities = field(default_factory=ModelCapabilities)
    empirically_verified: ModelCapabilities = field(default_factory=ModelCapabilities)
    status: str = "active"
    stale_mode: bool = False
    last_synced_at: Optional[str] = None


class ModelRegistry:
    """Central registry tracking models, pricing, capabilities, and telemetry for HERMES X."""

    _instance: Optional["ModelRegistry"] = None

    def __init__(self, cache_file: Optional[Path] = None):
        self.hermes_home = get_hermes_home()
        self.cache_dir = self.hermes_home / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_file = cache_file or (self.cache_dir / "dynamic_model_registry.json")
        self.legacy_cache_file = self.cache_dir / "openrouter_model_metadata.json"
        self._entries: Dict[str, RegistryEntry] = {}
        self.last_synced_at: Optional[str] = None
        self._load_cache()

    @classmethod
    def get_instance(cls) -> "ModelRegistry":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None

    def _load_cache(self) -> None:
        """Load from dynamic registry cache, falling back to bundled inventories."""
        bundled_dyn = Path(__file__).resolve().parent / "data" / "dynamic_model_registry.json"
        dyn_source = self.cache_file if self.cache_file.exists() else (bundled_dyn if bundled_dyn.exists() else None)
        if dyn_source is not None:
            try:
                with open(dyn_source, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.last_synced_at = data.get("last_synced_at")
                models = data.get("models", {})
                for k, v in models.items():
                    pricing_data = v.get("pricing", {})
                    p_in = float(pricing_data.get("prompt_per_million", 0.0))
                    p_out = float(pricing_data.get("completion_per_million", 0.0))
                    r_fee = float(pricing_data.get("request_fee", 0.0))
                    p_known = bool(pricing_data.get("pricing_known", True))
                    default_status = "verified_free" if (p_known and p_in == 0.0 and p_out == 0.0 and r_fee == 0.0) else ("verified_paid" if p_known else "unknown")
                    pricing = ModelPricing(
                        prompt_per_million=p_in,
                        completion_per_million=p_out,
                        request_fee=r_fee,
                        currency=pricing_data.get("currency", "USD"),
                        pricing_known=p_known,
                        pricing_status=pricing_data.get("pricing_status", default_status),
                    )
                    reported = ModelCapabilities(**(v.get("reported_capabilities") or {}))
                    verified = ModelCapabilities(**(v.get("empirically_verified") or {}))
                    entry = RegistryEntry(
                        id=v.get("id", k),
                        name=v.get("name", k),
                        family=v.get("family", "unknown"),
                        provider_source=v.get("provider_source", "openrouter"),
                        context_window=int(v.get("context_window", 128000)),
                        max_output_tokens=int(v.get("max_output_tokens", 8192)),
                        pricing=pricing,
                        reported_capabilities=reported,
                        empirically_verified=verified,
                        status=v.get("status", "active"),
                        stale_mode=bool(v.get("stale_mode", False)),
                        last_synced_at=v.get("last_synced_at"),
                    )
                    self._entries[k] = entry
                logger.info("Loaded %d models from dynamic registry cache.", len(self._entries))
            except Exception as e:
                logger.warning("Failed to parse dynamic registry cache: %s", e)

        # Fallback to free models inventory in hermes_home or bundled
        free_inv_paths = [
            self.hermes_home / "free_models_inventory.json",
            Path(__file__).resolve().parent / "data" / "free_models_inventory.json",
        ]
        for free_inv_path in free_inv_paths:
            if free_inv_path.exists():
                try:
                    with open(free_inv_path, "r", encoding="utf-8") as f:
                        inv_data = json.load(f)
                    for item in inv_data:
                        m_id = item.get("id")
                        if not m_id or m_id in self._entries:
                            continue
                        family = m_id.split("/")[0] if "/" in m_id else "unknown"
                        verified_free = bool(item.get("pricing_verified_free") is True)
                        entry = RegistryEntry(
                            id=m_id,
                            name=item.get("name", m_id),
                            family=family,
                            provider_source="openrouter",
                            context_window=int(item.get("context", 128000)),
                            max_output_tokens=int(item.get("max_output", 8192) or 8192),
                            pricing=ModelPricing(
                                prompt_per_million=0.0,
                                completion_per_million=0.0,
                                pricing_known=verified_free,
                                pricing_status="verified_free" if verified_free else "unknown",
                            ),
                            reported_capabilities=ModelCapabilities(
                                tool_calling=bool(item.get("tools", True)),
                                structured_outputs=True,
                                reasoning=bool(item.get("reasoning", False)),
                                vision=bool(item.get("vision", False)),
                            ),
                            empirically_verified=ModelCapabilities(
                                tool_calling=bool(item.get("tools", True)),
                                vision=bool(item.get("vision", False)),
                            ),
                            status="active",
                            stale_mode=False,
                        )
                        self._entries[m_id] = entry
                    logger.info("Merged verified free models inventory into registry.")
                    break
                except Exception as e:
                    logger.warning("Failed to merge free models inventory: %s", e)

        # Register verified direct-provider models
        _DIRECT_PROVIDER_MODELS = [
            RegistryEntry(
                id="nvidia-direct:nvidia/nemotron-3-ultra-550b-a55b",
                name="NVIDIA Nemotron 3 Ultra 550B (Direct NIM)",
                family="nvidia-direct",
                provider_source="nvidia-direct",
                context_window=1048576,
                max_output_tokens=8192,
                pricing=ModelPricing(prompt_per_million=0.0, completion_per_million=0.0),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=True,
                    vision=False,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=False,
                ),
                status="active",
                stale_mode=False,
            ),
            RegistryEntry(
                id="nvidia-direct:nvidia/nemotron-3.5-super-vl-120b-a12b",
                name="NVIDIA Nemotron 3.5 Super VL (Direct NIM)",
                family="nvidia-direct",
                provider_source="nvidia-direct",
                context_window=131072,
                max_output_tokens=8192,
                pricing=ModelPricing(prompt_per_million=0.0, completion_per_million=0.0),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=True,
                    vision=True,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=True,
                ),
                status="active",
                stale_mode=False,
            ),
            RegistryEntry(
                id="nvidia-direct:mistralai/codestral-22b-instruct-v0.1",
                name="NVIDIA Mistral Codestral 22B (Direct NIM)",
                family="nvidia-direct",
                provider_source="nvidia-direct",
                context_window=32768,
                max_output_tokens=8192,
                pricing=ModelPricing(prompt_per_million=0.0, completion_per_million=0.0),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=True,
                    vision=False,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=False,
                ),
                status="active",
                stale_mode=False,
            ),
            RegistryEntry(
                id="google-direct:gemini-3.5-flash-lite",
                name="Google Gemini 3.5 Flash Lite (Direct)",
                family="google-direct",
                provider_source="google-direct",
                context_window=1048576,
                max_output_tokens=8192,
                pricing=ModelPricing(prompt_per_million=0.0, completion_per_million=0.0),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=False,
                    vision=True,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=True,
                ),
                status="active",
                stale_mode=False,
            ),
            RegistryEntry(
                id="google-direct:gemini-2.0-flash-lite",
                name="Google Gemini 2.0 Flash Lite (Direct)",
                family="google-direct",
                provider_source="google-direct",
                context_window=1048576,
                max_output_tokens=8192,
                pricing=ModelPricing(prompt_per_million=0.0, completion_per_million=0.0),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=False,
                    vision=True,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=True,
                ),
                status="active",
                stale_mode=False,
            ),
            RegistryEntry(
                id="alibaba-direct:qwen-flash",
                name="Alibaba Qwen Flash (Direct — DashScope International)",
                family="alibaba-direct",
                provider_source="alibaba-direct",
                context_window=131072,
                max_output_tokens=8192,
                pricing=ModelPricing(prompt_per_million=0.0, completion_per_million=0.0),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=True,
                    vision=False,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=False,
                ),
                status="active",
                stale_mode=False,
            ),
            RegistryEntry(
                id="alibaba-direct:qwen-plus",
                name="Alibaba Qwen Plus (Direct — DashScope International)",
                family="alibaba-direct",
                provider_source="alibaba-direct",
                context_window=131072,
                max_output_tokens=8192,
                pricing=ModelPricing(
                    prompt_per_million=0.0,
                    completion_per_million=0.0,
                    pricing_known=False,
                    pricing_status="unknown",
                ),
                reported_capabilities=ModelCapabilities(
                    tool_calling=True,
                    structured_outputs=True,
                    reasoning=True,
                    vision=False,
                ),
                empirically_verified=ModelCapabilities(
                    tool_calling=True,
                    vision=False,
                ),
                status="active",
                stale_mode=False,
            ),
        ]
        for direct_entry in _DIRECT_PROVIDER_MODELS:
            self._entries[direct_entry.id] = direct_entry
        logger.info("Registered %d verified direct-provider models.", len(_DIRECT_PROVIDER_MODELS))

    def save_cache(self) -> None:
        """Atomically persist registry entries to disk cache."""
        payload = {
            "version": REGISTRY_CACHE_VERSION,
            "last_synced_at": self.last_synced_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "count": len(self._entries),
            "models": {
                k: {
                    "id": entry.id,
                    "name": entry.name,
                    "family": entry.family,
                    "provider_source": entry.provider_source,
                    "context_window": entry.context_window,
                    "max_output_tokens": entry.max_output_tokens,
                    "pricing": asdict(entry.pricing),
                    "reported_capabilities": asdict(entry.reported_capabilities),
                    "empirically_verified": asdict(entry.empirically_verified),
                    "status": entry.status,
                    "stale_mode": entry.stale_mode,
                    "last_synced_at": entry.last_synced_at,
                }
                for k, entry in self._entries.items()
            },
        }
        temp_file = self.cache_file.with_suffix(".tmp")
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            temp_file.replace(self.cache_file)
        except Exception as e:
            logger.error("Failed to write dynamic model registry cache: %s", e)

    def sync_catalog(self, force: bool = False, timeout: float = 8.0) -> bool:
        """Fetch live models catalog from OpenRouter and update registry."""
        req = urllib.request.Request(
            OPENROUTER_MODELS_URL,
            headers={"User-Agent": "hermes-x/1.0", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            items = data.get("data", [])
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for item in items:
                model_id = item.get("id")
                if not model_id:
                    continue
                pricing_raw = item.get("pricing", {}) or {}
                raw_prompt = pricing_raw.get("prompt")
                raw_completion = pricing_raw.get("completion")
                if raw_prompt is not None and raw_completion is not None:
                    prompt_per_m = round(float(raw_prompt) * 1_000_000, 4)
                    completion_per_m = round(float(raw_completion) * 1_000_000, 4)
                    is_zero = (prompt_per_m == 0.0 and completion_per_m == 0.0)
                    pricing = ModelPricing(
                        prompt_per_million=prompt_per_m,
                        completion_per_million=completion_per_m,
                        pricing_known=True,
                        pricing_status="verified_free" if is_zero else "verified_paid",
                    )
                else:
                    pricing = ModelPricing(
                        prompt_per_million=0.0,
                        completion_per_million=0.0,
                        pricing_known=False,
                        pricing_status="unknown",
                    )
                arch = item.get("architecture", {})
                modality = arch.get("modality", "")
                has_vision = "image" in modality or "multimodal" in modality
                params = item.get("supported_parameters", [])
                supports_tools = "tools" in params or "function_call" in params
                family = model_id.split("/")[0] if "/" in model_id else "unknown"

                prev_verified = ModelCapabilities()
                if model_id in self._entries:
                    prev_verified = self._entries[model_id].empirically_verified

                entry = RegistryEntry(
                    id=model_id,
                    name=item.get("name", model_id),
                    family=family,
                    provider_source="openrouter",
                    context_window=int(item.get("context_length", 128000)),
                    max_output_tokens=int(item.get("top_provider", {}).get("max_completion_tokens", 8192) or 8192),
                    pricing=pricing,
                    reported_capabilities=ModelCapabilities(
                        tool_calling=supports_tools,
                        structured_outputs="response_format" in params,
                        reasoning="reasoning" in params or "reasoner" in model_id or "r1" in model_id,
                        vision=has_vision,
                    ),
                    empirically_verified=prev_verified,
                    status="active",
                    stale_mode=False,
                    last_synced_at=now_iso,
                )
                self._entries[model_id] = entry
            self.last_synced_at = now_iso
            self.save_cache()
            logger.info("Successfully synced %d models from OpenRouter API.", len(items))
            return True
        except Exception as e:
            logger.warning("OpenRouter catalog live sync failed (%s); keeping cached models.", e)
            for entry in self._entries.values():
                entry.stale_mode = True
            return False

    @classmethod
    def get_model(cls, model_slug: str) -> Optional[RegistryEntry]:
        """Lookup model by exact slug or alias."""
        inst = cls.get_instance()
        norm_slug = model_slug.strip().lower()
        if norm_slug in inst._entries:
            return inst._entries[norm_slug]
        for k, entry in inst._entries.items():
            if k.lower() == norm_slug or k.split("/")[-1].lower() == norm_slug:
                return entry
        return None

    def search_models(
        self,
        filter_category: Optional[str] = None,
        query: Optional[str] = None,
        min_context: Optional[int] = None,
        require_tools: bool = True,
        max_prompt_cost: Optional[float] = None,
        limit: int = 25,
    ) -> List[RegistryEntry]:
        """Search and filter registry entries based on operational criteria."""
        results: List[RegistryEntry] = []
        cat_lower = (filter_category or "").strip().lower()
        q_lower = (query or "").strip().lower()

        for entry in self._entries.values():
            if entry.status != "active":
                continue
            if require_tools and not entry.reported_capabilities.tool_calling:
                continue
            if min_context and entry.context_window < min_context:
                continue
            if max_prompt_cost and entry.pricing.prompt_per_million > max_prompt_cost:
                continue

            if cat_lower:
                if cat_lower in {"coding", "code", "dev"}:
                    if not any(sub in entry.id.lower() for sub in ["coder", "code", "sonnet", "deepseek", "qwen", "laguna", "north"]):
                        continue
                elif cat_lower in {"reasoning", "reason", "math"}:
                    if not (entry.reported_capabilities.reasoning or "reasoner" in entry.id.lower() or "o3" in entry.id.lower() or "o1" in entry.id.lower() or "flint" in entry.id.lower() or "ultra" in entry.id.lower()):
                        continue
                elif cat_lower in {"vision", "multimodal", "image"}:
                    if not entry.reported_capabilities.vision:
                        continue
                elif cat_lower in {"fast", "cheap", "economical"}:
                    if entry.pricing.prompt_per_million > 1.0 or entry.pricing.completion_per_million > 3.0:
                        continue
                elif cat_lower in {"free", "zero_cost"}:
                    if not (entry.pricing.prompt_per_million == 0.0 and entry.pricing.completion_per_million == 0.0) and ":free" not in entry.id and entry.id != "openrouter/free":
                        continue
                elif cat_lower in {"orchestrator", "ceo", "flagship"}:
                    is_flagship_free = any(sub in entry.id.lower() for sub in ["ultra", "nemotron", "flint"])
                    if not (is_flagship_free or entry.pricing.prompt_per_million >= 1.0) or not entry.reported_capabilities.tool_calling:
                        continue

            if q_lower:
                if q_lower not in entry.id.lower() and q_lower not in entry.name.lower():
                    continue

            results.append(entry)
            if len(results) >= limit:
                break

        return results

    def verify_capability(self, model_slug: str, capability: str) -> bool:
        entry = self.get_model(model_slug)
        if not entry:
            return False
        return getattr(entry.reported_capabilities, capability, False)

    @classmethod
    def list_models(cls) -> List[RegistryEntry]:
        inst = cls.get_instance()
        return list(inst._entries.values())

    @classmethod
    def get_category_models(cls, category: str, limit: int = 25) -> List[RegistryEntry]:
        return cls.get_instance().search_models(filter_category=category, limit=limit)

    @classmethod
    def get_free_models(cls, require_tools: bool = True, limit: int = 25) -> List[RegistryEntry]:
        return cls.get_instance().search_models(filter_category="free", require_tools=require_tools, limit=limit)

    @classmethod
    def get_direct_provider_models(cls) -> List[RegistryEntry]:
        inst = cls.get_instance()
        return [
            entry for entry in inst._entries.values()
            if entry.provider_source in {"google-direct", "alibaba-direct", "nvidia-direct"}
        ]

    @staticmethod
    def parse_compound_model_id(compound_id: str) -> tuple[str, str]:
        raw = (compound_id or "").strip()
        if ":" in raw:
            left, _, right = raw.partition(":")
            if "-direct" in left or left in {"google", "alibaba", "nvidia", "openrouter"}:
                return left, right
        return "", raw

    @staticmethod
    def normalize_model_identifier(model_id: str, provider: str) -> str:
        raw_model = (model_id or "").strip()
        prov_norm = (provider or "").strip().lower()

        parsed_provider, parsed_model = ModelRegistry.parse_compound_model_id(raw_model)
        if parsed_provider:
            raw_model = parsed_model
            if not prov_norm or prov_norm == "openrouter":
                prov_norm = parsed_provider

        if prov_norm in {"openrouter", "nous", "kilocode"}:
            return raw_model

        if prov_norm in {"nvidia-direct", "nvidia"}:
            if raw_model.endswith(":free"):
                raw_model = raw_model[:-5]
            return raw_model

        if prov_norm in {"google-direct", "gemini", "google"}:
            if raw_model.startswith("google/"):
                raw_model = raw_model.split("google/", 1)[1]
            if raw_model.startswith("models/"):
                raw_model = raw_model.split("models/", 1)[1]
            return raw_model

        if prov_norm in {"alibaba-direct", "alibaba", "dashscope"}:
            if raw_model.startswith("qwen/"):
                raw_model = raw_model.split("qwen/", 1)[1]
            if raw_model.startswith("alibaba/"):
                raw_model = raw_model.split("alibaba/", 1)[1]
            return raw_model

        return raw_model

