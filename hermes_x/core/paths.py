"""
Shared path resolution utilities for HERMES X.
"""

from __future__ import annotations

import os
from pathlib import Path


def get_hermes_home() -> Path:
    """Resolve the active HERMES_HOME directory with safe fallbacks."""
    env_home = os.environ.get("HERMES_HOME")
    if env_home and Path(env_home).is_dir():
        return Path(env_home).resolve()
    for parent in Path(__file__).resolve().parents:
        cand = parent / "hermes_home"
        if cand.is_dir():
            return cand
    cwd_cand = Path.cwd() / "hermes_home"
    if cwd_cand.is_dir():
        return cwd_cand
    return Path("~/.hermes").expanduser().resolve()

