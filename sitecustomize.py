"""
Sitecustomize bootstrap for HERMES X.
Automatically loaded by Python at startup when this directory is on PYTHONPATH.
Initializes the HERMES X Multi-Provider Runtime Integration unless disabled via
HERMES_X_DISABLE_SITECUSTOMIZE=1.
"""

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if os.environ.get("HERMES_X_DISABLE_SITECUSTOMIZE", "").strip().lower() not in {"1", "true", "yes"}:
    try:
        from hermes_x.core.runtime_bootstrap import install_runtime_integration
        install_runtime_integration()
    except Exception:
        # Never block Python startup if optional integration fails early
        pass
