"""
HERMES X Model Governance Module (Telegram Commands & manage_models Tool).
"""

from hermes_x.governance.manage_models_tool import (
    MANAGE_MODELS_SCHEMA,
    manage_models,
)
from hermes_x.governance.model_commands import (
    handle_model_assignments_command,
    handle_model_costs_command,
    handle_model_rollback_command,
    handle_model_set_command,
    handle_model_status_command,
    handle_models_command,
)

__all__ = [
    "MANAGE_MODELS_SCHEMA",
    "handle_model_assignments_command",
    "handle_model_costs_command",
    "handle_model_rollback_command",
    "handle_model_set_command",
    "handle_model_status_command",
    "handle_models_command",
    "manage_models",
]

