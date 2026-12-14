"""Makes `python -m unittest tests.test_x` behave like `python -m unittest discover -s tests`.

Discovery imports each test module by its top-level name and never runs this file. Here, put this directory on
sys.path so test modules can import each other the same way, and isolate HOME before any of them loads.
"""

import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

import test_review_isolation  # noqa: F401
