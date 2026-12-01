"""GPU sandboxes for sbxd: which NVIDIA GPUs this daemon may hand out, and what a sandbox's OCI spec needs to use them
through gVisor's nvproxy (`runsc --nvproxy`).

Which GPUs: the /dev/nvidia<N> device nodes this process can open. Inside a Slurm job that constrains devices
(ConstrainDevices=yes) those are the job's GPUs and no others, so a pilot started with `--gres=gpu:k` hands out
exactly its k GPUs; `--gpus 0,3` (indices N of /dev/nvidia<N>) narrows that, `--gpus none` turns GPUs off.

What a sandbox gets (docker's NVIDIA runtime does the same with a root hook; here it is plain OCI spec entries, so no
privilege is needed): the device nodes /dev/nvidiactl, /dev/nvidia-uvm, /dev/nvidia-uvm-tools and its own
/dev/nvidia<N>, listed in spec.linux.devices, which is how nvproxy learns which GPUs the sandbox may use; the host
driver's user-space libraries (libcuda, libnvidia-ml, ...) found through ldconfig's cache, bound read-only into the
image's library directory under each name ldconfig lists; nvidia-smi bound into /usr/bin. sbxd runs ldconfig in the
sandbox after it starts so the image's linker cache finds them. The image's CUDA runtime must be one the host driver
supports, as with docker. Python 3.9+, standard library only.
"""
import glob, os, platform, re, subprocess

CTL = ("/dev/nvidiactl", "/dev/nvidia-uvm", "/dev/nvidia-uvm-tools")
DRIVER_LIB = re.compile(r"lib(cuda|cudadebugger|nvidia-(ml|ptxjitcompiler|nvvm|gpucomp|cfg|allocator))\.so")
TOOLS = ("nvidia-smi", "nvidia-debugdump")
# Daytona's GpuType names (what the SDK sends as gpu_type), matched against nvidia-smi's product name
TYPES = (("RTX-PRO-6000", r"RTX PRO 6000"), ("RTX-4090", r"RTX 4090"), ("RTX-5090", r"RTX 5090"),
         ("H100", r"\bH100\b"), ("H200", r"\bH200\b"), ("H800", r"\bH800\b"), ("B200", r"\bB200\b"),
         ("B300", r"\bB300\b"), ("GB200", r"\bGB200\b"), ("A100", r"\bA100\b"), ("L40S", r"\bL40S\b"),
         ("L4", r"\bL4\b"), ("A10G", r"\bA10G\b"), ("V100", r"\bV100\b"))


def _can_open(path):
    try:
        os.close(os.open(path, os.O_RDWR))
        return True
    except OSError:
        return False


def discover(which="auto", dev_dir="/dev"):
    """-> (GPU device paths this daemon may use, control device paths). `which`: auto | none | comma list of N."""
    if which == "none":
        return [], []
    ctl = [p for p in (os.path.join(dev_dir, os.path.basename(c)) for c in CTL) if os.path.exists(p) and _can_open(p)]
    if not ctl or not ctl[0].endswith("nvidiactl"):
        return [], []
    found = sorted((p for p in glob.glob(os.path.join(dev_dir, "nvidia*")) if re.fullmatch(r"nvidia\d+", os.path.basename(p))),
                   key=lambda p: int(p.rsplit("nvidia", 1)[1]))
    if which != "auto":
        want = {int(x) for x in which.split(",") if x.strip()}
        found = [p for p in found if int(p.rsplit("nvidia", 1)[1]) in want]
    return [p for p in found if _can_open(p)], ctl


def type_of(product_name):
    """nvidia-smi's product name ("NVIDIA H100 80GB HBM3") -> Daytona's GpuType name ("H100"); unknown names are
    returned without their "NVIDIA " prefix."""
    for name, pat in TYPES:
        if re.search(pat, product_name):
            return name
    return re.sub(r"^NVIDIA\s+", "", product_name.strip())


def query_type():
    """The GPU type of this node, from nvidia-smi ('' when it cannot tell)."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=60).stdout.decode()
    except (OSError, subprocess.TimeoutExpired):
        return ""
    names = [type_of(x) for x in out.splitlines() if x.strip()]
    return names[0] if names else ""


def normalize_types(types):
    """A create's gpu_type (a name, a list of names, or None) -> a list of upper-case names; [] means any type."""
    if not types:
        return []
    if isinstance(types, str):
        types = [types]
    return [str(t).strip().upper() for t in types if str(t).strip()]


def type_ok(node_type, wanted):
    return not wanted or (node_type or "").upper() in wanted


def driver_files(ldconfig_out=None):
    """-> ({name ldconfig lists: host file it resolves to}, {tool: host path}) for the NVIDIA driver's user space."""
    if ldconfig_out is None:
        ldconfig = next((p for p in ("/sbin/ldconfig", "/usr/sbin/ldconfig") if os.path.exists(p)), "ldconfig")
        ldconfig_out = subprocess.run([ldconfig, "-p"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      timeout=60).stdout.decode("utf-8", "replace")
    arch = {"x86_64": "x86-64", "aarch64": "AArch64"}.get(platform.machine(), "")
    libs = {}
    for line in ldconfig_out.splitlines():
        m = re.match(r"\s*(\S+) \(([^)]*)\) => (\S+)", line)
        if m and DRIVER_LIB.match(m.group(1)) and (not arch or arch in m.group(2)):
            libs.setdefault(m.group(1), os.path.realpath(m.group(3)))
    tools = {}
    for t in TOOLS:
        for d in ("/usr/bin", "/usr/local/bin", "/bin"):
            if os.path.exists(os.path.join(d, t)):
                tools[t] = os.path.realpath(os.path.join(d, t))
                break
    return libs, tools


def lib_dir(rootfs_has):
    """The image directory the driver libraries go to: Debian's multiarch directory when the image has it, else
    /usr/lib64. `rootfs_has(path)` says whether an in-image path is a directory."""
    multi = "/usr/lib/%s-linux-gnu" % platform.machine()
    return multi if rootfs_has(multi) else "/usr/lib64"


def add_to_spec(spec, gpus, ctl, libs, tools, libdir, stat=os.stat):
    """Give the OCI spec `spec` the GPU device nodes `gpus` (plus `ctl`), the driver libraries and the tools."""
    devs = spec.setdefault("linux", {}).setdefault("devices", [])
    for p in list(ctl) + list(gpus):
        st = stat(p)
        devs.append({"path": p, "type": "c", "major": os.major(st.st_rdev), "minor": os.minor(st.st_rdev),
                     "fileMode": 0o666, "uid": 0, "gid": 0})
    mounts = spec.setdefault("mounts", [])
    for name, real in sorted(libs.items()):  # each name ldconfig lists, and the versioned file, all bind the same file
        for dst in sorted({name, os.path.basename(real)}):
            mounts.append({"destination": libdir + "/" + dst, "type": "bind", "source": real,
                           "options": ["rbind", "ro"]})
    for t, p in sorted(tools.items()):
        mounts.append({"destination": "/usr/bin/" + t, "type": "bind", "source": p, "options": ["rbind", "ro"]})
    return spec
