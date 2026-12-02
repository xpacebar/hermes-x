"""
Cost governance, spend ceilings, transactional reservation ledger, and telemetry guard for HERMES X.

Enforces:
  - Hard per-task safety cap ($2.50 per turn/delegation by default, or $0.00 for strict free-only)
  - Departmental monthly budget allocations
  - Company-wide monthly warning ($100.00) and hard ceilings ($150.00)
  - Atomic SQLite transactional reservations (thread-safe & multi-process-safe)
  - Lease extension (heartbeat) and conservative UNCERTAIN state on expiry/crash
  - Immutable per-settlement ledger (cost_settlements) for authoritative monthly accounting
  - Stale pricing detection and pricing confidence tracking
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

from hermes_x.core.paths import get_hermes_home

logger = logging.getLogger("hermes_x.core.cost_guard")

DEFAULT_PER_TASK_CEILING_USD = 2.50
DEFAULT_MONTHLY_HARD_CEILING_USD = 150.00
DEFAULT_MONTHLY_WARNING_USD = 100.00
DEFAULT_DEPARTMENT_LIMIT_USD = 35.00
DEFAULT_RESERVATION_TTL_SECONDS = 300.0
DEFAULT_MAX_PRICING_AGE_SECONDS = 86400.0


def _validate_budget_value(raw: Any, field_name: str) -> float:
    """Validate that a configured budget/cost value is a finite non-negative float."""
    if isinstance(raw, bool):
        raise ValueError(f"Invalid boolean value for '{field_name}': {raw!r}")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric value for '{field_name}': {raw!r}") from exc
    if math.isnan(val) or math.isinf(val) or val < 0.0:
        raise ValueError(f"Budget '{field_name}' must be finite and >= 0.0, got {val!r}")
    return val


def _billing_month_for_ts(ts: Optional[float] = None) -> str:
    """Return YYYY-MM calendar month string in UTC for a Unix timestamp."""
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m")


def _parse_iso_utc(ts_str: Optional[str]) -> Optional[float]:
    """Parse an ISO-8601 UTC timestamp like 2026-10-26T07:25:00Z into Unix seconds."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        cleaned = ts_str.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return None


class CostGuard:
    """Enterprise cost enforcement, atomic reservation ledger, and spend tracking engine for HERMES X."""

    _instance: Optional["CostGuard"] = None
    _instance_lock: threading.Lock = threading.Lock()

    def __init__(self, policy_path: Optional[Path] = None, db_path: Optional[Path] = None):
        self.hermes_home = get_hermes_home()
        self.policy_path = policy_path or (self.hermes_home / "model_policy.yaml")
        self.db_path = db_path or (self.hermes_home / "state.db")
        self._policy: Dict[str, Any] = {}
        self._rw_lock = threading.RLock()
        self._load_policy()
        self._init_db()

    @classmethod
    def get_instance(cls) -> "CostGuard":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        with cls._instance_lock:
            cls._instance = None

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        """Ensure required ledger and telemetry tables exist in state.db."""
        try:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_model_usage (
                        session_id TEXT NOT NULL,
                        model TEXT NOT NULL,
                        billing_provider TEXT NOT NULL DEFAULT '',
                        billing_base_url TEXT NOT NULL DEFAULT '',
                        billing_mode TEXT NOT NULL DEFAULT '',
                        task TEXT NOT NULL DEFAULT '',
                        api_call_count INTEGER NOT NULL DEFAULT 0,
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                        actual_cost_usd REAL NOT NULL DEFAULT 0.0,
                        first_seen REAL NOT NULL DEFAULT 0.0,
                        last_seen REAL NOT NULL DEFAULT 0.0,
                        PRIMARY KEY (session_id, model, billing_provider, billing_base_url, billing_mode, task)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cost_reservations (
                        reservation_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        department TEXT NOT NULL,
                        model TEXT NOT NULL,
                        reserved_usd REAL NOT NULL,
                        settled_usd REAL,
                        status TEXT NOT NULL CHECK (status IN ('RESERVED', 'SETTLED', 'RELEASED', 'EXPIRED', 'UNCERTAIN')),
                        pricing_confidence TEXT NOT NULL DEFAULT 'unknown',
                        reason TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        last_heartbeat_at REAL NOT NULL DEFAULT 0.0,
                        expires_at REAL NOT NULL,
                        settled_at REAL
                    )
                    """
                )
                # Non-destructive schema migration for existing Phase 4/5 DBs
                existing_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(cost_reservations)").fetchall()
                }
                if "pricing_confidence" not in existing_cols:
                    conn.execute("ALTER TABLE cost_reservations ADD COLUMN pricing_confidence TEXT NOT NULL DEFAULT 'unknown'")
                if "last_heartbeat_at" not in existing_cols:
                    conn.execute("ALTER TABLE cost_reservations ADD COLUMN last_heartbeat_at REAL NOT NULL DEFAULT 0.0")

                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_cost_reservations_status_exp
                    ON cost_reservations (status, expires_at)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cost_settlements (
                        settlement_id TEXT PRIMARY KEY,
                        reservation_id TEXT UNIQUE NOT NULL,
                        task_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        department TEXT NOT NULL,
                        model TEXT NOT NULL,
                        billing_provider TEXT NOT NULL DEFAULT '',
                        billing_month TEXT NOT NULL,
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        settled_usd REAL NOT NULL,
                        pricing_confidence TEXT NOT NULL DEFAULT 'unknown',
                        late_settlement INTEGER NOT NULL DEFAULT 0,
                        settled_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_cost_settlements_month_dept
                    ON cost_settlements (billing_month, department)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cost_guard_metrics (
                        metric_key TEXT PRIMARY KEY,
                        metric_value INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                for key in ("blocked_requests", "failed_settlements", "uncertain_reservations", "late_settlements"):
                    conn.execute(
                        "INSERT OR IGNORE INTO cost_guard_metrics (metric_key, metric_value) VALUES (?, 0)",
                        (key,),
                    )
            finally:
                conn.close()
        except Exception as exc:
            logger.error("Failed initializing CostGuard database tables at %s: %s", self.db_path, exc)

    def _load_policy(self) -> Dict[str, Any]:
        if self.policy_path.is_file():
            try:
                with open(self.policy_path, "r", encoding="utf-8") as f:
                    loaded = yaml.safe_load(f)
                if loaded is None:
                    self._policy = {}
                elif isinstance(loaded, dict):
                    self._policy = loaded
                else:
                    raise ValueError("model_policy.yaml root must be a mapping")
            except Exception as exc:
                logger.error("Failed loading model_policy.yaml in CostGuard: %s", exc)
                raise
        return self._policy

    @property
    def per_task_hard_ceiling(self) -> float:
        self._load_policy()
        cost_controls = self._policy.get("cost_controls", {}) or {}
        defaults = self._policy.get("defaults", {}) or {}
        raw = cost_controls.get("per_task_hard_ceiling_usd")
        if raw is None:
            raw = defaults.get("max_turn_cost_usd")
        if raw is None:
            return DEFAULT_PER_TASK_CEILING_USD
        return _validate_budget_value(raw, "per_task_hard_ceiling_usd")

    @property
    def monthly_hard_ceiling(self) -> float:
        self._load_policy()
        cost_controls = self._policy.get("cost_controls", {}) or {}
        raw = cost_controls.get("hard_monthly_ceiling_usd")
        if raw is None:
            return DEFAULT_MONTHLY_HARD_CEILING_USD
        return _validate_budget_value(raw, "hard_monthly_ceiling_usd")

    @property
    def monthly_warning_threshold(self) -> float:
        self._load_policy()
        cost_controls = self._policy.get("cost_controls", {}) or {}
        raw = cost_controls.get("warning_threshold_usd")
        if raw is None:
            return DEFAULT_MONTHLY_WARNING_USD
        return _validate_budget_value(raw, "warning_threshold_usd")

    def get_department_limit(self, department: str) -> float:
        self._load_policy()
        dept_norm = (department or "orchestrator").strip().lower()
        dept_limits = (self._policy.get("cost_controls", {}) or {}).get("department_monthly_limits", {}) or {}
        raw = dept_limits.get(dept_norm)
        if raw is None:
            return DEFAULT_DEPARTMENT_LIMIT_USD
        return _validate_budget_value(raw, f"department_monthly_limits.{dept_norm}")

    def check_task_cost(self, cost_usd: float) -> Tuple[bool, str]:
        """Verify whether an estimated or incurred task cost complies with the per-task ceiling."""
        validated_cost = _validate_budget_value(cost_usd, "cost_usd")
        cap = self.per_task_hard_ceiling
        if validated_cost > cap:
            msg = (
                f"Hard spend ceiling breached: estimated/actual cost ${validated_cost:.4f} "
                f"exceeds per-task cap of ${cap:.2f} USD."
            )
            logger.warning(msg)
            return False, msg
        return True, "Task cost within budget limits."

    def estimate_request_cost_detailed(
        self,
        model_id: str,
        input_tokens: int = 0,
        max_output_tokens: int = 8192,
        registry: Optional[Any] = None,
        allow_unknown_pricing: Optional[bool] = None,
        allow_stale_pricing: Optional[bool] = None,
        unknown_pricing_fallback_usd: float = 0.50,
        provider_name: Optional[str] = None,
    ) -> Tuple[bool, float, str, str]:
        """
        Estimate maximum request cost from verified registry pricing with freshness checks.

        Returns (allowed, estimated_cost_usd, reason, pricing_confidence).
        Never treats unknown, missing, or unverified stale pricing as $0.00.
        """
        if input_tokens < 0 or max_output_tokens < 0:
            return False, 0.0, "Token counts must be non-negative.", "invalid"

        self._load_policy()
        cc = self._policy.get("cost_controls", {}) or {}
        if allow_unknown_pricing is None:
            allow_unknown_pricing = bool(cc.get("allow_unknown_pricing", False))
        if allow_stale_pricing is None:
            allow_stale_pricing = bool(cc.get("allow_stale_pricing", False))
        max_age = float(cc.get("max_pricing_age_seconds", DEFAULT_MAX_PRICING_AGE_SECONDS))

        if registry is None:
            from hermes_x.registry.model_registry import ModelRegistry
            entry = (
                (ModelRegistry.get_model(f"{provider_name}:{model_id}") if provider_name else None)
                or ModelRegistry.get_model(model_id)
            )
        else:
            entry = (
                (registry.get_model(f"{provider_name}:{model_id}") if provider_name and hasattr(registry, "get_model") else None)
                or (registry.get_model(model_id) if hasattr(registry, "get_model") else None)
            )

        if entry is None:
            if allow_unknown_pricing:
                est = _validate_budget_value(unknown_pricing_fallback_usd, "unknown_pricing_fallback_usd")
                return True, est, f"Unlisted model '{model_id}'; using conservative fallback estimate ${est:.4f}.", "unknown_fallback"
            return False, 0.0, f"Pricing unavailable: model '{model_id}' is not in ModelRegistry.", "rejected_unknown"

        pricing = entry.pricing
        if not getattr(pricing, "pricing_known", True) or getattr(pricing, "pricing_status", "") == "unknown":
            if allow_unknown_pricing:
                est = _validate_budget_value(unknown_pricing_fallback_usd, "unknown_pricing_fallback_usd")
                return True, est, f"Unknown pricing for '{model_id}'; using conservative fallback estimate ${est:.4f}.", "unknown_fallback"
            return False, 0.0, f"Pricing unknown for model '{model_id}'; cannot verify cost.", "rejected_unknown"

        is_stale = bool(getattr(entry, "stale_mode", False))
        synced_ts = _parse_iso_utc(getattr(entry, "last_synced_at", None))
        if synced_ts is not None and (time.time() - synced_ts) > max_age:
            is_stale = True

        prompt_rate = _validate_budget_value(pricing.prompt_per_million, "prompt_per_million")
        completion_rate = _validate_budget_value(pricing.completion_per_million, "completion_per_million")
        req_fee = _validate_budget_value(getattr(pricing, "request_fee", 0.0), "request_fee")

        estimated = (
            (float(input_tokens) / 1_000_000.0) * prompt_rate
            + (float(max_output_tokens) / 1_000_000.0) * completion_rate
            + req_fee
        )

        if is_stale:
            if not allow_stale_pricing:
                return False, 0.0, f"Pricing for '{model_id}' is stale; rejected under strict freshness policy.", "rejected_stale"
            fallback_est = _validate_budget_value(unknown_pricing_fallback_usd, "unknown_pricing_fallback_usd")
            conservative_est = round(max(estimated, fallback_est), 6)
            return True, conservative_est, f"Stale pricing for '{model_id}'; using conservative estimate ${conservative_est:.4f}.", "stale_conservative"

        return True, round(estimated, 6), "Estimated from verified registry pricing.", "verified"

    def estimate_request_cost(
        self,
        model_id: str,
        input_tokens: int = 0,
        max_output_tokens: int = 8192,
        registry: Optional[Any] = None,
        allow_unknown_pricing: Optional[bool] = None,
        allow_stale_pricing: Optional[bool] = None,
        unknown_pricing_fallback_usd: float = 0.50,
    ) -> Tuple[bool, float, str]:
        """Backwards-compatible 3-tuple wrapper around estimate_request_cost_detailed."""
        ok, est, msg, _ = self.estimate_request_cost_detailed(
            model_id=model_id,
            input_tokens=input_tokens,
            max_output_tokens=max_output_tokens,
            registry=registry,
            allow_unknown_pricing=allow_unknown_pricing,
            allow_stale_pricing=allow_stale_pricing,
            unknown_pricing_fallback_usd=unknown_pricing_fallback_usd,
        )
        return ok, est, msg

    def calculate_actual_cost(
        self,
        model_id: str,
        input_tokens: int,
        output_tokens: int,
        registry: Optional[Any] = None,
        provider_name: Optional[str] = None,
    ) -> Optional[float]:
        """Calculate actual cost from token usage if verified pricing exists; otherwise None."""
        if registry is None:
            from hermes_x.registry.model_registry import ModelRegistry
            entry = (
                (ModelRegistry.get_model(f"{provider_name}:{model_id}") if provider_name else None)
                or ModelRegistry.get_model(model_id)
            )
        else:
            entry = (
                (registry.get_model(f"{provider_name}:{model_id}") if provider_name and hasattr(registry, "get_model") else None)
                or (registry.get_model(model_id) if hasattr(registry, "get_model") else None)
            )

        if entry is None:
            return None
        pricing = entry.pricing
        if not getattr(pricing, "pricing_known", True) or getattr(pricing, "pricing_status", "") == "unknown":
            return None
        return round(
            (max(0, int(input_tokens)) / 1_000_000.0) * float(pricing.prompt_per_million)
            + (max(0, int(output_tokens)) / 1_000_000.0) * float(pricing.completion_per_million)
            + float(getattr(pricing, "request_fee", 0.0)),
            6,
        )

    def _expire_stale_unlocked(self, conn: sqlite3.Connection, now: float) -> int:
        """
        Transition timed-out RESERVED rows to UNCERTAIN rather than freeing their budget.

        Because an active or crashed worker may still incur provider charges after TTL,
        UNCERTAIN rows continue to count against available budget until reconciled.
        """
        cur = conn.execute(
            """
            UPDATE cost_reservations
            SET status = 'UNCERTAIN', reason = 'ttl_expired_unreconciled'
            WHERE status = 'RESERVED' AND expires_at <= ?
            """,
            (now,),
        )
        if cur.rowcount > 0:
            self._increment_metric_unlocked(conn, "uncertain_reservations", cur.rowcount)
        return cur.rowcount

    def _increment_metric_unlocked(self, conn: sqlite3.Connection, key: str, delta: int = 1) -> None:
        conn.execute(
            """
            INSERT INTO cost_guard_metrics (metric_key, metric_value) VALUES (?, ?)
            ON CONFLICT(metric_key) DO UPDATE SET metric_value = metric_value + excluded.metric_value
            """,
            (key, delta),
        )

    def _committed_and_reserved_unlocked(
        self, conn: sqlite3.Connection, billing_month: str, dept_norm: str
    ) -> Tuple[float, float, float, float]:
        """Return (monthly_committed, dept_committed, monthly_reserved_or_uncertain, dept_reserved_or_uncertain)."""
        monthly_committed = float(
            conn.execute(
                "SELECT COALESCE(SUM(settled_usd), 0.0) FROM cost_settlements WHERE billing_month = ?",
                (billing_month,),
            ).fetchone()[0]
            or 0.0
        )
        dept_committed = float(
            conn.execute(
                "SELECT COALESCE(SUM(settled_usd), 0.0) FROM cost_settlements WHERE billing_month = ? AND department = ?",
                (billing_month, dept_norm),
            ).fetchone()[0]
            or 0.0
        )
        monthly_reserved = float(
            conn.execute(
                "SELECT COALESCE(SUM(reserved_usd), 0.0) FROM cost_reservations WHERE status IN ('RESERVED', 'UNCERTAIN')"
            ).fetchone()[0]
            or 0.0
        )
        dept_reserved = float(
            conn.execute(
                "SELECT COALESCE(SUM(reserved_usd), 0.0) FROM cost_reservations WHERE status IN ('RESERVED', 'UNCERTAIN') AND department = ?",
                (dept_norm,),
            ).fetchone()[0]
            or 0.0
        )
        return monthly_committed, dept_committed, monthly_reserved, dept_reserved

    def reserve_budget(
        self,
        task_id: str,
        department: str,
        model: str,
        estimated_cost_usd: float,
        ttl_seconds: float = DEFAULT_RESERVATION_TTL_SECONDS,
        session_id: str = "default",
        pricing_confidence: str = "verified",
    ) -> Tuple[bool, str, str]:
        """
        Atomically check per-task, department, and monthly ceilings and reserve budget.

        Returns (allowed, reservation_id, message).
        """
        est = _validate_budget_value(estimated_cost_usd, "estimated_cost_usd")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")

        dept_norm = (department or "orchestrator").strip().lower()
        task_cap = self.per_task_hard_ceiling
        dept_limit = self.get_department_limit(dept_norm)
        monthly_cap = self.monthly_hard_ceiling
        now = time.time()
        billing_month = _billing_month_for_ts(now)

        with self._rw_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire_stale_unlocked(conn, now)

                if est > task_cap:
                    self._increment_metric_unlocked(conn, "blocked_requests")
                    conn.execute("COMMIT")
                    msg = (
                        f"Hard spend ceiling breached: estimated cost ${est:.4f} "
                        f"exceeds per-task cap of ${task_cap:.2f} USD."
                    )
                    logger.warning(msg)
                    return False, "", msg

                monthly_committed, dept_committed, monthly_reserved, dept_reserved = (
                    self._committed_and_reserved_unlocked(conn, billing_month, dept_norm)
                )

                if dept_committed + dept_reserved + est > dept_limit:
                    self._increment_metric_unlocked(conn, "blocked_requests")
                    conn.execute("COMMIT")
                    msg = (
                        f"Department '{dept_norm}' monthly budget limit reached: "
                        f"committed ${dept_committed:.4f} + reserved/uncertain ${dept_reserved:.4f} + planned ${est:.4f} "
                        f"exceeds allocation of ${dept_limit:.2f} USD."
                    )
                    logger.warning(msg)
                    return False, "", msg

                if monthly_committed + monthly_reserved + est > monthly_cap:
                    self._increment_metric_unlocked(conn, "blocked_requests")
                    conn.execute("COMMIT")
                    msg = (
                        f"Monthly company hard ceiling reached: "
                        f"committed ${monthly_committed:.4f} + reserved/uncertain ${monthly_reserved:.4f} + planned ${est:.4f} "
                        f"exceeds cap of ${monthly_cap:.2f} USD."
                    )
                    logger.warning(msg)
                    return False, "", msg

                reservation_id = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO cost_reservations (
                        reservation_id, task_id, session_id, department, model,
                        reserved_usd, settled_usd, status, pricing_confidence, reason,
                        created_at, last_heartbeat_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'RESERVED', ?, '', ?, ?, ?)
                    """,
                    (
                        reservation_id,
                        task_id,
                        session_id,
                        dept_norm,
                        model,
                        est,
                        pricing_confidence,
                        now,
                        now,
                        now + ttl_seconds,
                    ),
                )
                conn.execute("COMMIT")
                return True, reservation_id, f"Reserved ${est:.4f} (id={reservation_id})."
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                logger.error("Failed reserving budget: %s", exc)
                return False, "", f"Budget reservation error: {exc}"
            finally:
                conn.close()

    def extend_reservation(self, reservation_id: str, ttl_seconds: float = DEFAULT_RESERVATION_TTL_SECONDS) -> bool:
        """Extend the lease (heartbeat) of an active RESERVED or UNCERTAIN reservation."""
        if not reservation_id or ttl_seconds <= 0:
            return False
        now = time.time()
        with self._rw_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE cost_reservations
                    SET status = 'RESERVED', last_heartbeat_at = ?, expires_at = ?
                    WHERE reservation_id = ? AND status IN ('RESERVED', 'UNCERTAIN')
                    """,
                    (now, now + ttl_seconds, reservation_id),
                )
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                logger.error("Failed extending reservation '%s': %s", reservation_id, exc)
                return False
            finally:
                conn.close()

    def settle_reservation(
        self,
        reservation_id: str,
        actual_cost_usd: Optional[float] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model: Optional[str] = None,
        billing_provider: str = "openrouter",
        skill: Optional[str] = None,
    ) -> Tuple[bool, float, str]:
        """
        Atomically and idempotently settle an active or UNCERTAIN (late) reservation.

        - Prevents duplicate settlement (idempotent return if already SETTLED).
        - If actual_cost_usd is None (missing usage/pricing), settles conservatively at reserved_usd.
        - Writes an immutable row to cost_settlements keyed by billing_month.
        """
        if not reservation_id:
            return False, 0.0, "Missing reservation_id."

        if actual_cost_usd is not None:
            actual_cost_usd = _validate_budget_value(actual_cost_usd, "actual_cost_usd")

        now = time.time()
        billing_month = _billing_month_for_ts(now)
        with self._rw_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT task_id, session_id, department, model, reserved_usd, settled_usd, status, pricing_confidence
                    FROM cost_reservations
                    WHERE reservation_id = ?
                    """,
                    (reservation_id,),
                ).fetchone()

                if not row:
                    self._increment_metric_unlocked(conn, "failed_settlements")
                    conn.execute("COMMIT")
                    return False, 0.0, f"Reservation '{reservation_id}' not found."

                task_id, session_id, dept_norm, res_model, reserved_usd, prev_settled, status, confidence = row
                if status == "SETTLED":
                    conn.execute("COMMIT")
                    return True, float(prev_settled or 0.0), f"Reservation '{reservation_id}' already settled (idempotent)."

                if status not in {"RESERVED", "UNCERTAIN"}:
                    self._increment_metric_unlocked(conn, "failed_settlements")
                    conn.execute("COMMIT")
                    return False, 0.0, f"Reservation '{reservation_id}' in terminal state '{status}'."

                is_late = 1 if status == "UNCERTAIN" else 0
                if is_late:
                    self._increment_metric_unlocked(conn, "late_settlements")
                    logger.warning("Settling late reservation '%s' that had exceeded TTL.", reservation_id)

                settled_cost = float(reserved_usd) if actual_cost_usd is None else float(actual_cost_usd)
                target_model = model or res_model

                conn.execute(
                    """
                    UPDATE cost_reservations
                    SET status = 'SETTLED', settled_usd = ?, settled_at = ?, reason = ?
                    WHERE reservation_id = ? AND status IN ('RESERVED', 'UNCERTAIN')
                    """,
                    (settled_cost, now, "settled_late" if is_late else "settled", reservation_id),
                )

                settlement_id = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO cost_settlements (
                        settlement_id, reservation_id, task_id, session_id, department,
                        model, billing_provider, billing_month, input_tokens, output_tokens,
                        settled_usd, pricing_confidence, late_settlement, settled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        settlement_id,
                        reservation_id,
                        task_id,
                        session_id,
                        dept_norm,
                        target_model,
                        billing_provider,
                        billing_month,
                        max(0, int(input_tokens)),
                        max(0, int(output_tokens)),
                        settled_cost,
                        confidence,
                        is_late,
                        now,
                    ),
                )

                task_tag = f"dept:{dept_norm}"
                if skill:
                    task_tag += f"|skill:{skill.strip().lower()}"

                conn.execute(
                    """
                    INSERT INTO session_model_usage (
                        session_id, model, billing_provider, billing_base_url, billing_mode,
                        task, api_call_count, input_tokens, output_tokens,
                        cache_read_tokens, cache_write_tokens, reasoning_tokens,
                        estimated_cost_usd, actual_cost_usd, first_seen, last_seen
                    ) VALUES (?, ?, ?, '', '', ?, 1, ?, ?, 0, 0, 0, ?, ?, ?, ?)
                    ON CONFLICT(session_id, model, billing_provider, billing_base_url, billing_mode, task)
                    DO UPDATE SET
                        api_call_count = api_call_count + 1,
                        input_tokens = input_tokens + excluded.input_tokens,
                        output_tokens = output_tokens + excluded.output_tokens,
                        estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd,
                        actual_cost_usd = actual_cost_usd + excluded.actual_cost_usd,
                        last_seen = excluded.last_seen
                    """,
                    (
                        session_id,
                        target_model,
                        billing_provider,
                        task_tag,
                        max(0, int(input_tokens)),
                        max(0, int(output_tokens)),
                        settled_cost,
                        settled_cost,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                return True, settled_cost, f"Settled ${settled_cost:.4f} (reserved ${reserved_usd:.4f})."
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                logger.error("Failed settling reservation '%s': %s", reservation_id, exc)
                return False, 0.0, f"Settlement error: {exc}"
            finally:
                conn.close()

    def release_reservation(
        self,
        reservation_id: str,
        reason: str = "released",
        confirmed_no_charge: bool = True,
    ) -> bool:
        """
        Idempotently release a reservation when confirmed_no_charge=True,
        or mark it UNCERTAIN (preserving conservative budget hold) when execution
        status is unknown (e.g. network timeout after request send).
        """
        if not reservation_id:
            return False
        now = time.time()
        with self._rw_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status FROM cost_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if not row:
                    conn.execute("COMMIT")
                    return False

                current_status = row[0]
                if current_status == "RELEASED" and confirmed_no_charge:
                    conn.execute("COMMIT")
                    return True
                if current_status == "SETTLED":
                    conn.execute("COMMIT")
                    return False

                if confirmed_no_charge:
                    cur = conn.execute(
                        """
                        UPDATE cost_reservations
                        SET status = 'RELEASED', settled_usd = 0.0, settled_at = ?, reason = ?
                        WHERE reservation_id = ? AND status IN ('RESERVED', 'UNCERTAIN')
                        """,
                        (now, reason[:128], reservation_id),
                    )
                else:
                    cur = conn.execute(
                        """
                        UPDATE cost_reservations
                        SET status = 'UNCERTAIN', reason = ?
                        WHERE reservation_id = ? AND status = 'RESERVED'
                        """,
                        (reason[:128], reservation_id),
                    )
                    if cur.rowcount > 0:
                        self._increment_metric_unlocked(conn, "uncertain_reservations", cur.rowcount)
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                logger.error("Failed releasing reservation '%s': %s", reservation_id, exc)
                return False
            finally:
                conn.close()

    def reconcile_uncertain_reservation(
        self,
        reservation_id: str,
        actual_cost_usd: Optional[float] = None,
        no_charge: bool = False,
        billing_provider: str = "openrouter",
    ) -> Tuple[bool, str]:
        """Operator/recovery reconciliation for UNCERTAIN reservations after crash or timeout."""
        if no_charge:
            ok = self.release_reservation(reservation_id, reason="operator_confirmed_no_charge", confirmed_no_charge=True)
            return ok, "Released uncertain reservation with $0.00 charge." if ok else "Could not release reservation."
        ok, settled, msg = self.settle_reservation(
            reservation_id,
            actual_cost_usd=actual_cost_usd,
            billing_provider=billing_provider,
        )
        return ok, msg

    def get_current_month_department_spend(
        self, department: str, billing_month: Optional[str] = None
    ) -> float:
        """Query authoritative immutable cost_settlements for current calendar month spend by department."""
        if not self.db_path.is_file():
            return 0.0

        dept_norm = (department or "").strip().lower()
        target_month = billing_month or _billing_month_for_ts()

        try:
            conn = self._connect()
            try:
                if dept_norm:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(settled_usd), 0.0) FROM cost_settlements WHERE billing_month = ? AND department = ?",
                        (target_month, dept_norm),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(settled_usd), 0.0) FROM cost_settlements WHERE billing_month = ?",
                        (target_month,),
                    ).fetchone()
                return float(row[0] or 0.0) if row else 0.0
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("Error querying monthly department spend: %s", exc)
            return 0.0

    def check_department_budget(self, department: str, planned_cost_usd: float = 0.0) -> Tuple[bool, str]:
        """Check whether a department has remaining budget in the current monthly cycle."""
        planned = _validate_budget_value(planned_cost_usd, "planned_cost_usd")
        limit = self.get_department_limit(department)
        current_spend = self.get_current_month_department_spend(department)
        total_projected = current_spend + planned

        if total_projected > limit:
            msg = (
                f"Department '{department}' monthly budget limit reached: "
                f"current spend ${current_spend:.2f} + planned ${planned:.2f} "
                f"exceeds allocation of ${limit:.2f} USD."
            )
            logger.warning(msg)
            return False, msg
        return True, f"Department '{department}' spend (${current_spend:.2f}/${limit:.2f}) is healthy."

    def record_usage(
        self,
        session_id: str,
        department: str,
        model: str,
        cost_usd: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        skill: Optional[str] = None,
        billing_provider: str = "openrouter",
        recorded_at: Optional[float] = None,
    ) -> bool:
        """Stamp attributed model usage into cost_settlements and session_model_usage."""
        validated_cost = _validate_budget_value(cost_usd, "cost_usd")
        dept_norm = department.strip().lower()
        task_tag = f"dept:{dept_norm}"
        if skill:
            task_tag += f"|skill:{skill.strip().lower()}"

        now_ts = recorded_at if recorded_at is not None else time.time()
        billing_month = _billing_month_for_ts(now_ts)
        with self._rw_lock:
            try:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        INSERT INTO cost_settlements (
                            settlement_id, reservation_id, task_id, session_id, department,
                            model, billing_provider, billing_month, input_tokens, output_tokens,
                            settled_usd, pricing_confidence, late_settlement, settled_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'direct_record', 0, ?)
                        """,
                        (
                            uuid.uuid4().hex,
                            f"direct_{uuid.uuid4().hex}",
                            task_tag,
                            session_id,
                            dept_norm,
                            model,
                            billing_provider,
                            billing_month,
                            max(0, int(input_tokens)),
                            max(0, int(output_tokens)),
                            validated_cost,
                            now_ts,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO session_model_usage (
                            session_id, model, billing_provider, billing_base_url, billing_mode,
                            task, api_call_count, input_tokens, output_tokens,
                            cache_read_tokens, cache_write_tokens, reasoning_tokens,
                            estimated_cost_usd, actual_cost_usd, first_seen, last_seen
                        ) VALUES (?, ?, ?, '', '', ?, 1, ?, ?, 0, 0, 0, ?, ?, ?, ?)
                        ON CONFLICT(session_id, model, billing_provider, billing_base_url, billing_mode, task)
                        DO UPDATE SET
                            api_call_count = api_call_count + 1,
                            input_tokens = input_tokens + excluded.input_tokens,
                            output_tokens = output_tokens + excluded.output_tokens,
                            estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd,
                            actual_cost_usd = actual_cost_usd + excluded.actual_cost_usd,
                            last_seen = excluded.last_seen
                        """,
                        (
                            session_id,
                            model,
                            billing_provider,
                            task_tag,
                            max(0, int(input_tokens)),
                            max(0, int(output_tokens)),
                            validated_cost,
                            validated_cost,
                            now_ts,
                            now_ts,
                        ),
                    )
                    conn.execute("COMMIT")
                    return True
                finally:
                    conn.close()
            except Exception as exc:
                logger.warning("Failed recording usage: %s", exc)
                return False

    def get_accounting_summary(
        self, department: Optional[str] = None, billing_month: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return safe authoritative financial accounting telemetry without exposing secrets."""
        now = time.time()
        target_month = billing_month or _billing_month_for_ts(now)
        monthly_cap = self.monthly_hard_ceiling
        dept_norm = (department or "orchestrator").strip().lower()
        dept_limit = self.get_department_limit(dept_norm)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn, now)

            monthly_actual, dept_actual, reserved_total, reserved_dept = (
                self._committed_and_reserved_unlocked(conn, target_month, dept_norm)
            )
            unresolved_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM cost_reservations WHERE status IN ('RESERVED', 'UNCERTAIN')"
                ).fetchone()[0]
                or 0
            )
            active_reserved_count = int(
                conn.execute("SELECT COUNT(*) FROM cost_reservations WHERE status = 'RESERVED'").fetchone()[0] or 0
            )
            uncertain_count = int(
                conn.execute("SELECT COUNT(*) FROM cost_reservations WHERE status = 'UNCERTAIN'").fetchone()[0] or 0
            )
            metrics = {
                row[0]: int(row[1])
                for row in conn.execute("SELECT metric_key, metric_value FROM cost_guard_metrics").fetchall()
            }
            conn.execute("COMMIT")
        finally:
            conn.close()

        return {
            "billing_month": target_month,
            "per_task_hard_ceiling_usd": self.per_task_hard_ceiling,
            "monthly_hard_ceiling_usd": monthly_cap,
            "monthly_warning_threshold_usd": self.monthly_warning_threshold,
            "actual_monthly_usd": round(monthly_actual, 6),
            "reserved_monthly_usd": round(reserved_total, 6),
            "remaining_monthly_usd": round(max(0.0, monthly_cap - monthly_actual - reserved_total), 6),
            "department": dept_norm,
            "department_limit_usd": dept_limit,
            "department_actual_usd": round(dept_actual, 6),
            "department_reserved_usd": round(reserved_dept, 6),
            "department_remaining_usd": round(max(0.0, dept_limit - dept_actual - reserved_dept), 6),
            "blocked_requests": metrics.get("blocked_requests", 0),
            "failed_settlements": metrics.get("failed_settlements", 0),
            "uncertain_reservations": uncertain_count,
            "active_reservations": active_reserved_count,
            "unresolved_reservations": unresolved_count,
            "late_settlements": metrics.get("late_settlements", 0),
        }
