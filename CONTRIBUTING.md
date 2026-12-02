# Contributing to HERMES X

Thank you for your interest in contributing to HERMES X! As an open-source project, we welcome improvements to model provider adapters, failover policies, evaluation benchmarks, and tooling.

## Code of Conduct

We are committed to providing a welcoming, inclusive, and harassment-free experience for everyone. Please treat all contributors and users with respect.

## Development Workflow

1. **Fork & Branch**: Create a feature branch for your changes (`git checkout -b feature/amazing-feature`).
2. **Local Testing**:
   - Write tests for any new provider integrations or failover edge cases.
   - Run the test suite: `python tests/test_model_routing_suite.py`.
   - Run environment verification: `python scripts/verify_environment.py`.
3. **Security Standards**:
   - NEVER commit real credentials, access tokens, or private endpoints.
   - Parameterize all external services using environment variables.
4. **Pull Requests**:
   - Provide a clear summary of what was changed and why.
   - Ensure all existing and new tests pass.

