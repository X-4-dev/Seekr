"""Put tools/ip-rotator on sys.path so tests can `import manager.*`.

`ip-rotator` contains a hyphen and so cannot be a Python package; this shim is
what makes the manager importable without renaming the directory.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
