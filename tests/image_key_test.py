"""Image keys with --image-key-extra: the daemon's key (sbxd/sbxd.py image_key) equals a sha256 of the documented
fields, with the extra fields merged in ("format" replaced, "with_context" fields only for images with a build
context), and the gateway's key (gateway/gateway.py image_key, which picks nodes that already hold an image) equals the
daemon's for the same node settings. Without the extra fields every key is what it was. No sandbox or node needed.

usage: python3 tests/image_key_test.py          Exit 0 only if every check passes.
"""
import hashlib, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sbxd"))
sys.path.insert(0, os.path.join(ROOT, "gateway"))
import sbxd  # noqa: E402
import gateway  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print("%-58s %s %s" % (name, "PASS" if ok else "FAIL", detail))
    if not ok:
        fails.append(name)


def sha(fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:32]


PLAIN = {"image": "python:3.11-slim"}
CTX = {"dockerfile": "FROM python:3.11-slim\nCOPY a.txt /a.txt\n", "build_context": {"a.txt": "aGkK"}}
EXTRA = {"format": 7, "with_context": {"context_dirs": 1}}

sbxd.builder.ARCH, sbxd.builder.ENV_OUTSIDE = "amd64", False
base_plain = {"image": "python:3.11-slim", "dockerfile": "", "build_context": {}, "format": sbxd.IMAGE_FORMAT}
base_ctx = {"image": "", "dockerfile": CTX["dockerfile"], "build_context": CTX["build_context"],
            "format": sbxd.IMAGE_FORMAT, "context_umask": sbxd.CONTEXT_UMASK}

sbxd.IMAGE_KEY_EXTRA = {}
check("no extra: key of an image reference unchanged", sbxd.image_key(PLAIN) == sha(base_plain))
check("no extra: key of a build with context unchanged", sbxd.image_key(CTX) == sha(base_ctx))

sbxd.IMAGE_KEY_EXTRA = EXTRA
check("extra: format replaced, with_context left out",
      sbxd.image_key(PLAIN) == sha(dict(base_plain, format=7)))
check("extra: with_context fields added for a build context",
      sbxd.image_key(CTX) == sha(dict(base_ctx, format=7, context_dirs=1)))
check("extra: keys differ from the keys without it", sbxd.image_key(PLAIN) != sha(base_plain))

for arch, env_outside in (("amd64", False), ("arm64", False), ("amd64", True)):
    sbxd.builder.ARCH, sbxd.builder.ENV_OUTSIDE = arch, env_outside
    for extra in ({}, EXTRA, {"site": "x"}):
        sbxd.IMAGE_KEY_EXTRA = extra
        for spec_name, spec in (("ref", PLAIN), ("context", CTX)):
            check("gateway == daemon: %s %s env_outside=%s extra=%s" % (spec_name, arch, env_outside, bool(extra)),
                  gateway.image_key(spec, arch, env_outside, extra or None) == sbxd.image_key(spec))

check("gateway constants equal the daemon's",
      (gateway.IMAGE_FORMAT, gateway.CONTEXT_UMASK) == (sbxd.IMAGE_FORMAT, sbxd.CONTEXT_UMASK))
print("image_key: %s" % ("passed" if not fails else "FAILED %s" % fails))
sys.exit(1 if fails else 0)
