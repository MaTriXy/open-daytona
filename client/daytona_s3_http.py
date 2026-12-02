"""Kept so `PYTHONPATH=<open-daytona>/client` and `import daytona_s3_http` keep working; the module is open_daytona.daytona_s3_http."""
import sys as _sys
from open_daytona import daytona_s3_http as _m
_sys.modules[__name__] = _m
