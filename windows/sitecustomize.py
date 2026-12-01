"""Let the embedded Python find the SDK and declared packages in a workspace shell."""
import os
import sys

if paths := os.environ.get("ERGON_PYTHONPATH"):
    sys.path[:0] = paths.split(os.pathsep)
