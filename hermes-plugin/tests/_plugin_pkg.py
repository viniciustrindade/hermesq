"""Loads the plugin directory as a package without running its __init__ (that pulls the
platform adapter, which needs Hermes); the modules under test use relative imports."""

import importlib
import sys
import types
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PACKAGE = "wt_router_plugin"


def load(name):
    if PACKAGE not in sys.modules:
        stub = types.ModuleType(PACKAGE)
        stub.__path__ = [str(PLUGIN_DIR)]
        sys.modules[PACKAGE] = stub
    return importlib.import_module(f"{PACKAGE}.{name}")
