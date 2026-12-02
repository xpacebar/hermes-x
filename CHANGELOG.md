# HERMES X Changelog

All notable changes to the HERMES X distribution will be documented in this file.

## [1.0.0] - 2026-11-12

### Initial Public Distribution Release
- **Source Modularization**: Extracted custom enterprise extensions into the first-class `hermes_x` package namespace (`hermes_x.core`, `hermes_x.providers`, `hermes_x.registry`, `hermes_x.governance`).
- **Dynamic 4-Tier Provider Failover**: Deterministic failover across OpenRouter, NVIDIA NIM, Google Gemini, and Alibaba Cloud DashScope.
- **Provider Health Tracker**: Added exponential backoff, jitter, and shared free-tier circuit breaker mechanics (`hermes_x.providers.provider_health`).
- **CostGuard Budget Engine**: Implemented hard budget limit enforcement per task ($2.50 ceiling) to eliminate runaway execution costs.
- **Dynamic Registry & Policy Engine**: Synchronized OpenRouter free model catalog with compound ID parsing and 8-tier hierarchy resolution.
- **Telegram Gateway Hardening**: Secure slash command handling with parameterization and strict deny-by-default logic for unauthenticated interactions.
- **Sanitized Clean Distribution**: Stripped private operational databases, founder identifiers, hardcoded IP addresses, and commercial SME data.

