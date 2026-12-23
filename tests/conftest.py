"""Shared test setup: make the repo root importable.

The layers are top-level packages (layer1, layer2, ...) run with `python -m`
from the repo root, so the tests put that root on sys.path the same way.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
