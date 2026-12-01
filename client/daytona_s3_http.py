"""Let the Daytona Python SDK upload build contexts to an open-daytona gateway over plain http. Import it before the
SDK creates an Image with local files (Image.from_dockerfile with COPY sources, add_local_file, add_local_dir).

Why: the SDK uploads those files to S3 at the address GET /object-storage/push-access gives it (here: the gateway's
own S3 endpoint, gateway/daytona_compat.py), through obstore's S3Store, which refuses an http address unless
allow_http is set; the SDK never sets it and clears the environment while it builds the store, so no setting can.
This wraps the SDK's S3Store so that an http address gets allow_http. https addresses are left as they are, so
against a gateway behind https the SDK needs nothing. Tested with daytona 0.234.0 (and 2.x's bundled 0.x client).
"""
import importlib

_MODULES = ("daytona._async.object_storage", "daytona._sync.object_storage",
            "daytona.v0._async.object_storage", "daytona.v0._sync.object_storage")


def _allow_http(store_cls):
    def make(*args, **kwargs):
        if str(kwargs.get("endpoint", "")).startswith("http://"):
            kwargs["client_options"] = dict(kwargs.get("client_options") or {}, allow_http=True)
        return store_cls(*args, **kwargs)
    make._open_daytona = True
    return make


def patch():
    """Wrap S3Store in every SDK object-storage module present. -> the modules patched."""
    done = []
    for name in _MODULES:
        try:
            m = importlib.import_module(name)
        except ImportError:
            continue
        if not getattr(m.S3Store, "_open_daytona", False):
            m.S3Store = _allow_http(m.S3Store)
        done.append(name)
    return done


patch()
