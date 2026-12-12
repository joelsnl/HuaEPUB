#!/usr/bin/env python3
# Author: joelsnl and Anthropic Claude
"""
HuaEPUB entry point.

The desktop window is the default. ``--headless`` (or Linux with no display)
serves the browser app and does not load Qt.
"""

import multiprocessing
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.utils import sanitize_runtime_env
sanitize_runtime_env()

from gui.app import run


if __name__ == "__main__":
    # Required first, before anything else here, for multiprocessing.get_context
    # ("spawn") (core.utils.run_isolated_with_deadline) to work in the frozen
    # Windows build: without it, a frozen onefile exe launched as a spawned child
    # would just re-run the whole app (GUI or server) instead of the one isolated
    # fetch it was spawned for. A no-op everywhere else (unfrozen, or non-Windows).
    multiprocessing.freeze_support()
    raise SystemExit(run())
