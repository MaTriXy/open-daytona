"""Kept so `PYTHONPATH=<open-daytona>/client` and `import sbxclient` keep working; the module is open_daytona.sbxclient."""
import sys as _sys
from open_daytona import sbxclient as _m
_sys.modules[__name__] = _m
