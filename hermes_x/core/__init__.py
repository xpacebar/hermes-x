"""
HERMES X Core Runtime & Financial Governance Module.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_x.core.cost_guard import CostGuard
    from hermes_x.core.runtime_bootstrap import install_runtime_integration

__all__ = [
    "CostGuard",
    "install_runtime_integration",
]


def __getattr__(name: str):
    if name == "CostGuard":
        from hermes_x.core.cost_guard import CostGuard
        return CostGuard
    if name == "install_runtime_integration":
        from hermes_x.core.runtime_bootstrap import install_runtime_integration
        return install_runtime_integration
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
