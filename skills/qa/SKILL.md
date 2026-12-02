---
name: quality-assurance
description: Rigorous automated verification, edge-case testing, and output quality validation.
version: 1.0.0
---

# Quality Assurance & Verification Skill

## Purpose
Provides HERMES X agents with standardized verification checklists and testing procedures to guarantee that deliverables satisfy rigorous functional and non-functional requirements.

## Verification Checklist
1. **Functional Correctness**:
   - Verify inputs against schemas and edge cases (empty strings, null, boundary values).
   - Test error handling paths (network failure, HTTP 429/500, invalid credentials).
2. **Deterministic Output**:
   - Ensure machine-readable outputs (JSON/YAML) conform to strict specifications.
3. **Regression Safety**:
   - Confirm existing test suites continue to pass without regression.
4. **Documentation Sync**:
   - Ensure READMEs, API specifications, and code comments match implementation.

