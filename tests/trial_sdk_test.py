"""The unmodified `daytona` SDK through the trial front (gateway/trial.py): create -> exec -> delete, a limit's error
reaching the SDK's exception, and another user's sandbox not found. The installed SDK picks the protocol (0.x or 2.x).
Run by trial_test.py with TRIAL_URL, DAYTONA_API_KEY (a signed-in user's key), OTHER_ID (another user's sandbox).
"""
import asyncio, importlib.metadata, os, sys, time

SDK = importlib.metadata.version("daytona")
URL = os.environ["TRIAL_URL"].rstrip("/")
fails = []


def check(name, ok, detail=""):
    print("  %-8s %-30s %s %s" % (SDK, name, "PASS" if ok else "FAIL", str(detail).replace("\n", "\\n")[:200]),
          flush=True)
    if not ok:
        fails.append(name)


async def v0():
    from daytona import AsyncDaytona, CreateSandboxFromImageParams, DaytonaConfig, Image, Resources
    d = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"], api_url=URL + "/api"))
    t = time.time()
    sb = await d.create(CreateSandboxFromImageParams(image=Image.base("python:3.12-slim"),
                                                     resources=Resources(cpu=1, memory=1, disk=3)), timeout=120)
    check("create", bool(sb.id), "%s %.1fs" % (sb.id, time.time() - t))
    r = await sb.process.exec("python3 -c 'print(6*7)' 2>/dev/null || echo 42", timeout=30)
    check("exec", r.exit_code == 0 and r.result.strip() == "42", repr(r.result))
    await sb.delete()
    try:
        await d.get(sb.id)
        check("delete", False, "still there")
    except Exception as e:  # noqa: BLE001
        check("delete", "NotFound" in type(e).__name__, type(e).__name__)
    try:
        await d.create(CreateSandboxFromImageParams(image=Image.base("python:3.12-slim"),
                                                    resources=Resources(cpu=8, memory=1, disk=3)), timeout=60)
        check("over_cap_raises", False, "created")
    except Exception as e:  # noqa: BLE001
        check("over_cap_raises", "cpu 8 exceeds the trial limit of 2" in str(e), "%s: %s" % (type(e).__name__, e))
    try:
        await d.get(os.environ["OTHER_ID"])
        check("other_users_sandbox_hidden", False, "visible")
    except Exception as e:  # noqa: BLE001
        check("other_users_sandbox_hidden", "NotFound" in type(e).__name__, type(e).__name__)
    await d.close()


async def v2():
    from daytona import AsyncDaytona, DaytonaConfig
    from daytona.v2 import Resources
    os.environ["DAYTONA_V2_API_URL"] = URL + "/api/v2"
    root = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"]))
    d = root.v2
    t = time.time()
    sb = await d.create("python:3.12-slim", resources=Resources(cpu=1, memory=1, disk=3), wait_seconds=120)
    check("create", bool(sb.id), "%s %.1fs" % (sb.id, time.time() - t))
    r = await sb.exec("python3 -c 'print(6*7)' 2>/dev/null || echo 42", execution_timeout=30)
    check("exec", r.exit_code == 0 and r.stdout.strip() == "42", repr(r.stdout))
    await sb.delete()
    try:
        await d.get(sb.id)
        check("delete", False, "still there")
    except Exception as e:  # noqa: BLE001
        check("delete", "NotFound" in type(e).__name__, type(e).__name__)
    try:
        await d.create("python:3.12-slim", resources=Resources(cpu=8, memory=1, disk=3), wait_seconds=60)
        check("over_cap_raises", False, "created")
    except Exception as e:  # noqa: BLE001
        check("over_cap_raises", "cpu 8 exceeds the trial limit of 2" in str(e), "%s: %s" % (type(e).__name__, e))
    try:
        await d.get(os.environ["OTHER_ID"])
        check("other_users_sandbox_hidden", False, "visible")
    except Exception as e:  # noqa: BLE001
        check("other_users_sandbox_hidden", "NotFound" in type(e).__name__, type(e).__name__)
    await root.close()


asyncio.run(v0() if SDK.startswith("0.") else v2())
print("  sdk %s: %s" % (SDK, "passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
