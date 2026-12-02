"""
Provider Health & Quota Tracker for HERMES X.

Maintains per-provider and per-model availability status, cooldown periods,
requests-per-minute (RPM), requests-per-day (RPD), and failure classification
so the routing layer avoids hammering exhausted providers and prevents unnecessary
repeat requests when shared quotas are exhausted.
"""

from __future__ import annotations

import enum
import json
import logging
import math
import os
import random
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from hermes_x.core.paths import get_hermes_home

logger = logging.getLogger("hermes_x.providers.provider_health")

# ---------------------------------------------------------------------------
# Cooldown durations (seconds) by error category
# ---------------------------------------------------------------------------
COOLDOWN_DEFAULTS: Dict[str, float] = {
    "billing": 3600.0,             # 1 hour — quota/credits exhausted
    "rate_limit": 60.0,            # 1 minute — standard 429 backoff
    "upstream_rate_limit": 30.0,   # 30 s — upstream model rate-limited
    "overloaded": 30.0,            # 30 s — provider overloaded (503/529)
    "server_error": 15.0,          # 15 s — transient 500/502
    "model_not_found": 900.0,      # 15 min — model slug invalid / unavailable
    "auth": 300.0,                 # 5 min — may recover after credential refresh
    "auth_permanent": float("inf"),  # Never — operator must intervene
    "provider_policy_blocked": float("inf"),  # Never — operator must intervene
    "access_restricted": 1800.0,   # 30 min — e.g. region or account tier
    "timeout": 20.0,               # 20 s — transient network issue
    "unknown": 10.0,               # 10 s — conservative fallback
}

JITTER_FRACTION = 0.15  # ±15 % random jitter on cooldown durations
MIN_COOLDOWN_SECONDS = 5.0
CONSECUTIVE_FAILURE_ESCALATION_THRESHOLD = 3


class ProviderStatus(enum.Enum):
    """Computed availability of a provider at the current moment."""
    HEALTHY = "healthy"           # No cooldown, no permanent failure
    COOLING_DOWN = "cooling_down" # Temporarily unavailable, will recover
    DEGRADED = "degraded"         # Multiple failures but not fully cooled
    PERMANENT_FAILURE = "permanent_failure"  # Will not recover automatically


@dataclass
class ModelHealthRecord:
    """Per-model health tracking under a provider."""
    model_id: str
    cooldown_until: float = 0.0
    failure_count: int = 0
    consecutive_failures: int = 0
    last_error_reason: str = ""
    last_failure_at: float = 0.0

    def is_available(self, now: Optional[float] = None) -> bool:
        t = now or time.time()
        return t >= self.cooldown_until


@dataclass
class ProviderRecord:
    """Mutable health and quota record for a single named provider."""
    name: str
    cooldown_until: float = 0.0
    last_failure_at: float = 0.0
    last_success_at: float = 0.0
    failure_count: int = 0
    consecutive_failures: int = 0
    last_error_reason: str = ""
    permanent_failure: bool = False
    quota_reset_at: float = 0.0

    # Quota & Rate-limit metrics
    free_quota_exhausted: bool = False
    free_quota_exhausted_until: float = 0.0
    auth_failures: int = 0
    billing_errors: int = 0
    rate_limit_errors: int = 0
    consecutive_rate_limits: int = 0

    # Request rate metrics (sliding windows)
    requests_this_minute: int = 0
    minute_window_start: float = 0.0
    requests_today: int = 0
    day_window_start: float = 0.0

    # Per-model health tracking
    model_records: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def is_available(self, now: Optional[float] = None, model: Optional[str] = None) -> bool:
        """Return True if this provider (and optional specific model) can be used right now."""
        if self.permanent_failure:
            return False
        t = now or time.time()
        if t < self.cooldown_until:
            return False

        # If model is a free-tier model and provider free quota is exhausted
        if model and self.is_free_model(model):
            if self.free_quota_exhausted and t < self.free_quota_exhausted_until:
                return False

        # If specific model is in cooldown
        if model and model in self.model_records:
            m_rec = self.model_records[model]
            if t < m_rec.get("cooldown_until", 0.0):
                return False

        return True

    def is_free_model(self, model: str) -> bool:
        m = (model or "").lower()
        return ":free" in m or m == "openrouter/free" or m.endswith("-free")

    def status(self, now: Optional[float] = None) -> ProviderStatus:
        t = now or time.time()
        if self.permanent_failure:
            return ProviderStatus.PERMANENT_FAILURE
        if t < self.cooldown_until:
            return ProviderStatus.COOLING_DOWN
        if self.consecutive_failures >= CONSECUTIVE_FAILURE_ESCALATION_THRESHOLD:
            return ProviderStatus.DEGRADED
        return ProviderStatus.HEALTHY

    def seconds_until_available(self, now: Optional[float] = None) -> float:
        """Seconds remaining in cooldown, 0 if available."""
        if self.permanent_failure:
            return float("inf")
        t = now or time.time()
        return max(0.0, self.cooldown_until - t)

    def record_request(self, now: Optional[float] = None) -> None:
        t = now or time.time()
        # 1-minute window
        if t - self.minute_window_start >= 60.0:
            self.minute_window_start = t
            self.requests_this_minute = 1
        else:
            self.requests_this_minute += 1

        # 1-day window (86400s)
        if t - self.day_window_start >= 86400.0:
            self.day_window_start = t
            self.requests_today = 1
        else:
            self.requests_today += 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ProviderRecord":
        valid_fields = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**valid_fields)


class ProviderHealth:
    """
    Thread-safe, singleton provider health and quota tracker for HERMES X.
    """

    _instance: Optional["ProviderHealth"] = None
    _lock: threading.Lock = threading.Lock()

    def __init__(self, state_path: Optional[Path] = None):
        self._records: Dict[str, ProviderRecord] = {}
        self._rw_lock = threading.RLock()
        hermes_home = get_hermes_home()
        state_dir = hermes_home / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        self._state_path = state_path or (state_dir / "provider_health.json")
        self._load()

    @classmethod
    def get_instance(cls) -> "ProviderHealth":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """Testing hook to clear singleton."""
        with cls._lock:
            cls._instance = None

    def is_available(
        self,
        provider_name: str,
        now: Optional[float] = None,
        model: Optional[str] = None,
    ) -> bool:
        """Return True if the provider has no active cooldown and no permanent failure."""
        with self._rw_lock:
            rec = self._records.get(provider_name)
            if rec is None:
                return True
            return rec.is_available(now=now, model=model)

    def is_free_quota_exhausted(self, provider_name: str, now: Optional[float] = None) -> bool:
        """Return True if shared free quota is exhausted for this provider."""
        with self._rw_lock:
            rec = self._records.get(provider_name)
            if rec is None:
                return False
            t = now or time.time()
            return rec.free_quota_exhausted and t < rec.free_quota_exhausted_until

    def get_status(self, provider_name: str) -> ProviderStatus:
        with self._rw_lock:
            rec = self._records.get(provider_name)
            if rec is None:
                return ProviderStatus.HEALTHY
            return rec.status()

    def seconds_until_available(self, provider_name: str) -> float:
        with self._rw_lock:
            rec = self._records.get(provider_name)
            if rec is None:
                return 0.0
            return rec.seconds_until_available()

    def get_metrics(self, provider_name: str) -> Dict[str, Any]:
        """Return operational metrics for a provider."""
        with self._rw_lock:
            rec = self._records.get(provider_name)
            if rec is None:
                return {
                    "name": provider_name,
                    "status": "healthy",
                    "rpm": 0,
                    "rpd": 0,
                    "failure_count": 0,
                    "consecutive_failures": 0,
                    "seconds_until_available": 0.0,
                }
            return {
                "name": provider_name,
                "status": rec.status().value,
                "rpm": rec.requests_this_minute,
                "rpd": rec.requests_today,
                "failure_count": rec.failure_count,
                "consecutive_failures": rec.consecutive_failures,
                "last_error_reason": rec.last_error_reason,
                "free_quota_exhausted": rec.free_quota_exhausted,
                "seconds_until_available": rec.seconds_until_available(),
                "quota_reset_at": rec.quota_reset_at,
            }

    def record_request(self, provider_name: str, model: Optional[str] = None) -> None:
        """Record an in-flight API request for RPM/RPD budgeting."""
        with self._rw_lock:
            rec = self._records.setdefault(provider_name, ProviderRecord(name=provider_name))
            rec.record_request()
        self._save()

    def record_success(self, provider_name: str, model: Optional[str] = None) -> None:
        """Record a successful API call — resets consecutive failure counter."""
        with self._rw_lock:
            rec = self._records.setdefault(provider_name, ProviderRecord(name=provider_name))
            rec.last_success_at = time.time()
            if rec.consecutive_failures > 0:
                logger.info(
                    "Provider '%s' success after %d consecutive failures — resetting counter.",
                    provider_name, rec.consecutive_failures,
                )
            rec.consecutive_failures = 0
            rec.consecutive_rate_limits = 0
            rec.cooldown_until = 0.0

            if model and model in rec.model_records:
                rec.model_records[model]["consecutive_failures"] = 0
                rec.model_records[model]["cooldown_until"] = 0.0
        self._save()

    def record_failure(
        self,
        provider_name: str,
        reason: str = "unknown",
        retry_after_seconds: Optional[float] = None,
        model: Optional[str] = None,
        status_code: Optional[int] = None,
    ) -> None:
        """
        Record an API failure for a provider and compute its cooldown.
        Distinguishes HTTP 401, 402, 403, 404, 429, 5xx.
        """
        with self._rw_lock:
            now = time.time()
            rec = self._records.setdefault(provider_name, ProviderRecord(name=provider_name))
            rec.failure_count += 1
            rec.consecutive_failures += 1
            rec.last_failure_at = now
            rec.last_error_reason = reason

            if reason in {"auth", "auth_permanent"}:
                rec.auth_failures += 1
            elif reason == "billing":
                rec.billing_errors += 1
            elif reason in {"rate_limit", "upstream_rate_limit"}:
                rec.rate_limit_errors += 1
                rec.consecutive_rate_limits += 1

            is_permanent = reason in {"auth_permanent", "provider_policy_blocked"}
            rec.permanent_failure = is_permanent

            if (
                provider_name == "openrouter"
                and (rec.is_free_model(model or "") or reason in {"billing", "rate_limit"})
            ):
                if reason == "billing" or rec.consecutive_rate_limits >= 2:
                    self._mark_free_quota_exhausted_unlocked(rec, duration_seconds=3600.0)

            if model:
                m_rec = rec.model_records.setdefault(model, {
                    "model_id": model,
                    "failure_count": 0,
                    "consecutive_failures": 0,
                    "cooldown_until": 0.0,
                    "last_error_reason": reason,
                })
                m_rec["failure_count"] += 1
                m_rec["consecutive_failures"] += 1
                m_rec["last_error_reason"] = reason

            if not is_permanent:
                if retry_after_seconds is not None and retry_after_seconds > 0:
                    base_cooldown = max(MIN_COOLDOWN_SECONDS, float(retry_after_seconds))
                else:
                    base_cooldown = COOLDOWN_DEFAULTS.get(reason, COOLDOWN_DEFAULTS["unknown"])

                if rec.consecutive_failures >= CONSECUTIVE_FAILURE_ESCALATION_THRESHOLD:
                    multiplier = min(2.0 ** (rec.consecutive_failures - 2), 8.0)
                    base_cooldown = min(base_cooldown * multiplier, 7200.0)

                jitter = random.uniform(-JITTER_FRACTION, JITTER_FRACTION)
                final_cooldown = max(MIN_COOLDOWN_SECONDS, base_cooldown * (1.0 + jitter))

                rec.cooldown_until = max(rec.cooldown_until, now + final_cooldown)

                if model and model in rec.model_records:
                    rec.model_records[model]["cooldown_until"] = max(
                        rec.model_records[model]["cooldown_until"], now + final_cooldown
                    )

                logger.warning(
                    "Provider '%s' marked unavailable: reason=%s, cooldown=%.0fs, "
                    "consecutive=%d, model=%s",
                    provider_name, reason, final_cooldown,
                    rec.consecutive_failures, model or "n/a",
                )
            else:
                logger.error(
                    "Provider '%s' marked PERMANENTLY FAILED: reason=%s, model=%s. "
                    "Operator intervention required.",
                    provider_name, reason, model or "n/a",
                )

        self._save()

    def mark_free_quota_exhausted(self, provider_name: str, duration_seconds: float = 3600.0) -> None:
        """Mark a provider's shared free tier quota exhausted."""
        with self._rw_lock:
            rec = self._records.setdefault(provider_name, ProviderRecord(name=provider_name))
            self._mark_free_quota_exhausted_unlocked(rec, duration_seconds=duration_seconds)
        self._save()

    def _mark_free_quota_exhausted_unlocked(self, rec: ProviderRecord, duration_seconds: float) -> None:
        now = time.time()
        rec.free_quota_exhausted = True
        rec.free_quota_exhausted_until = max(rec.free_quota_exhausted_until, now + duration_seconds)
        logger.warning(
            "Provider '%s' free tier marked EXHAUSTED for %.0fs. Will avoid free models on this provider.",
            rec.name, duration_seconds,
        )

    def set_quota_reset(self, provider_name: str, reset_at_unix: float) -> None:
        """Record the provider's quota-reset timestamp (e.g. from X-RateLimit-Reset)."""
        with self._rw_lock:
            rec = self._records.setdefault(provider_name, ProviderRecord(name=provider_name))
            rec.quota_reset_at = reset_at_unix
            if rec.cooldown_until > 0:
                rec.cooldown_until = max(rec.cooldown_until, reset_at_unix)
        self._save()

    def reset_provider(self, provider_name: str) -> None:
        """Operator-initiated reset — clears all failures and cooldowns."""
        with self._rw_lock:
            self._records.pop(provider_name, None)
            logger.info("Provider '%s' health state reset by operator.", provider_name)
        self._save()

    def available_providers(
        self,
        candidates: List[str],
        now: Optional[float] = None,
        model: Optional[str] = None,
    ) -> List[str]:
        """Return candidates ordered healthy-first, then degraded, then cooling."""
        t = now or time.time()
        healthy, degraded, cooling = [], [], []
        for name in candidates:
            with self._rw_lock:
                rec = self._records.get(name)
            if rec is None:
                healthy.append(name)
                continue
            if rec.permanent_failure:
                continue
            if not rec.is_available(now=t, model=model):
                cooling.append(name)
                continue
            s = rec.status(t)
            if s == ProviderStatus.HEALTHY:
                healthy.append(name)
            elif s == ProviderStatus.DEGRADED:
                degraded.append(name)
            else:
                cooling.append(name)
        return healthy + degraded + cooling

    def get_all_records(self) -> Dict[str, ProviderRecord]:
        with self._rw_lock:
            return dict(self._records)

    @staticmethod
    def parse_http_error(status_code: int, error_body: Any = None, headers: Any = None) -> Tuple[str, float]:
        """
        Classify HTTP status codes and headers into (failover_reason, retry_after_seconds).
        Accurately distinguishes 401, 402, 403, 404, 429, 5xx.
        """
        headers = headers or {}
        retry_after: float = 0.0

        for h in ("retry-after", "Retry-After", "x-ratelimit-reset", "X-RateLimit-Reset"):
            val = headers.get(h)
            if val:
                try:
                    num = float(val)
                    if num > 1e9:
                        retry_after = max(0.0, num - time.time())
                    else:
                        retry_after = max(0.0, num)
                    break
                except (ValueError, TypeError):
                    pass

        body_str = str(error_body or "").lower()

        if status_code == 401:
            return "auth", retry_after or COOLDOWN_DEFAULTS["auth"]
        elif status_code == 402:
            return "billing", retry_after or COOLDOWN_DEFAULTS["billing"]
        elif status_code == 403:
            if "allocationquota" in body_str or "quota" in body_str or "free tier" in body_str:
                return "billing", retry_after or COOLDOWN_DEFAULTS["billing"]
            return "auth_permanent", float("inf")
        elif status_code == 404:
            return "model_not_found", retry_after or COOLDOWN_DEFAULTS["model_not_found"]
        elif status_code == 429:
            if "upstream" in body_str:
                return "upstream_rate_limit", retry_after or COOLDOWN_DEFAULTS["upstream_rate_limit"]
            return "rate_limit", retry_after or COOLDOWN_DEFAULTS["rate_limit"]
        elif status_code in {500, 502, 503, 504, 529}:
            if status_code in {503, 529} or "overloaded" in body_str:
                return "overloaded", retry_after or COOLDOWN_DEFAULTS["overloaded"]
            return "server_error", retry_after or COOLDOWN_DEFAULTS["server_error"]

        return "unknown", retry_after or COOLDOWN_DEFAULTS["unknown"]

    def _save(self) -> None:
        with self._rw_lock:
            payload = {
                "saved_at": time.time(),
                "providers": {
                    name: rec.to_dict()
                    for name, rec in self._records.items()
                },
            }
        tmp = self._state_path.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            tmp.replace(self._state_path)
        except Exception as exc:
            logger.debug("Failed to persist provider health state: %s", exc)

    def _load(self) -> None:
        if not self._state_path.exists():
            return
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            saved_at = data.get("saved_at", 0.0)
            now = time.time()
            is_stale = (now - saved_at) > 86400.0

            for name, rec_dict in data.get("providers", {}).items():
                try:
                    rec = ProviderRecord.from_dict(rec_dict)
                    if is_stale and not rec.permanent_failure:
                        rec.cooldown_until = 0.0
                        rec.consecutive_failures = 0
                        rec.free_quota_exhausted = False
                    self._records[name] = rec
                except Exception as exc:
                    logger.debug("Skipping malformed provider record '%s': %s", name, exc)
            logger.info(
                "Loaded provider health state: %d providers from %s",
                len(self._records), self._state_path,
            )
        except Exception as exc:
            logger.debug("Failed to load provider health state: %s", exc)

