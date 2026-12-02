"""Kept so `PYTHONPATH=<open-daytona>/client` and `import harbor_env` keep working; the module is open_daytona.harbor."""
import sys as _sys
from open_daytona import harbor as _m
_sys.modules[__name__] = _m
