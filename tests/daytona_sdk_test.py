"""Drive an official, unmodified `daytona` Python SDK against an open-daytona gateway through the calls
docs/daytona-compat.md lists as supported, and print PASS/FAIL per check. The installed SDK picks the suite:
0.x (the line agent harnesses such as Harbor pin) or 2.x (what a plain `pip install daytona` gives, v2 protocol).

usage, SDK 0.x: DAYTONA_API_URL=http://<gateway>:8790/api    DAYTONA_API_KEY=<pool token> python daytona_sdk_test.py
usage, SDK 2.x: DAYTONA_V2_API_URL=http://<gateway>:8790/api/v2 DAYTONA_API_KEY=<pool token> python daytona_sdk_test.py
With SDK 2.x and DAYTONA_V0_API_URL=http://<gateway>:8790/api set, the 0.x suite runs through the 2.x root's
bundled 0.x client, `AsyncDaytona().v0` (needs `pip install "daytona[v0-sdk]"`).
"""
import asyncio, importlib.metadata, os, sys, time, uuid

SDK = importlib.metadata.version("daytona")
fails = []


def check(name, ok, detail=""):
    print("%-28s %s %s" % (name, "PASS" if ok else "FAIL", str(detail).replace("\n", "\\n")[:240]), flush=True)
    if not ok:
        fails.append(name)


PERSIST_1 = "mkdir -p /tmp/sp && cd /tmp/sp && export FOO=bar && greet() { echo hi-$1; }"
PERSIST_2 = "pwd; echo $FOO; greet x"
PERSIST_WANT = ["/tmp/sp", "bar", "hi-x"]


async def suite_v0(via_root=False):
    if via_root:  # SDK 2.x: the bundled 0.x client, pointed here by DAYTONA_V0_API_URL
        from daytona import AsyncDaytona, DaytonaConfig
        from daytona.v0 import (CreateSandboxFromImageParams, DaytonaError, DaytonaNotFoundError, Image,
                                ListSandboxesQuery, Resources, SessionExecuteRequest)
        root = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"]))
        d = root.v0
    else:
        from daytona import (AsyncDaytona, CreateSandboxFromImageParams, DaytonaConfig, Image, ListSandboxesQuery,
                             Resources, SessionExecuteRequest)
        from daytona.common.errors import DaytonaError, DaytonaNotFoundError
        root = d = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"],
                                              api_url=os.environ["DAYTONA_API_URL"]))
    tag = uuid.uuid4().hex[:8]
    labels = {"suite": "open-daytona-sdk-test", "tag": tag}
    t = time.time()
    sb = await d.create(CreateSandboxFromImageParams(
        image=Image.base("debian:bookworm-slim"), resources=Resources(cpu=1, memory=1, disk=2),
        labels=labels, env_vars={"GREETING": "hello there"}, auto_stop_interval=30), timeout=900)
    check("create_from_image", bool(sb.id), "%s %.1fs state=%s" % (sb.id, time.time() - t, sb.state))
    try:
        r = await sb.process.exec("echo $GREETING; pwd; id -u", cwd="/tmp", timeout=30)
        check("exec", r.exit_code == 0 and r.result.split("\n")[:3] == ["hello there", "/tmp", "0"], repr(r.result))
        r = await sb.process.exec("exit 3", timeout=30)
        check("exec_rc", r.exit_code == 3, r.exit_code)
        r = await sb.process.exec("echo $X", env={"X": "from env"}, timeout=30)
        check("exec_env", r.result.strip() == "from env", repr(r.result))
        t = time.time()
        r = await sb.process.exec("sleep 20", timeout=2)
        check("exec_timeout", r.exit_code != 0 and time.time() - t < 15, "rc=%s" % r.exit_code)

        # Harbor's path: a session per command, run async, poll, then logs with stdout and stderr apart
        sess = "s-" + tag
        await sb.process.create_session(sess)
        resp = await sb.process.execute_session_command(
            sess, SessionExecuteRequest(command="echo to-out; echo to-err >&2; sleep 1; exit 5", run_async=True))
        cmd = await sb.process.get_session_command(sess, resp.cmd_id)
        while cmd.exit_code is None:
            await asyncio.sleep(0.5)
            cmd = await sb.process.get_session_command(sess, resp.cmd_id)
        logs = await sb.process.get_session_command_logs(sess, resp.cmd_id)
        check("session_async_logs", cmd.exit_code == 5 and logs.stdout.strip() == "to-out"
              and logs.stderr.strip() == "to-err", "rc=%s out=%r err=%r" % (cmd.exit_code, logs.stdout, logs.stderr))
        resp = await sb.process.execute_session_command(sess, SessionExecuteRequest(command="echo sync"))
        check("session_sync", resp.exit_code == 0 and (resp.stdout or resp.output or "").strip() == "sync",
              "rc=%s out=%r" % (resp.exit_code, resp.stdout))
        await sb.process.execute_session_command(sess, SessionExecuteRequest(command=PERSIST_1))
        resp = await sb.process.execute_session_command(sess, SessionExecuteRequest(command=PERSIST_2))
        got = (resp.stdout or "").split()
        check("session_state_persists", got == PERSIST_WANT, got)
        resp = await sb.process.execute_session_command(
            sess, SessionExecuteRequest(command="echo s-out; echo s-err >&2", run_async=True))
        out, err = [], []
        await sb.process.get_session_command_logs_async(sess, resp.cmd_id, out.append, err.append)
        check("session_logs_stream", "".join(out).strip() == "s-out" and "".join(err).strip() == "s-err",
              "out=%r err=%r" % (out, err))
        await sb.process.delete_session(sess)

        data = os.urandom(200000) + b"end"
        await sb.fs.upload_file(data, "/tmp/up/blob.bin")
        back = await sb.fs.download_file("/tmp/up/blob.bin")
        check("upload_download", back == data, "%d bytes" % len(back or b""))
        await sb.fs.create_folder("/tmp/up/dir", "755")
        info = await sb.fs.get_file_info("/tmp/up/blob.bin")
        check("file_info", info.size == len(data) and not info.is_dir, "size=%s" % info.size)
        names = sorted(f.name for f in await sb.fs.list_files("/tmp/up"))
        check("list_files", names == ["blob.bin", "dir"], names)
        await sb.fs.delete_file("/tmp/up/blob.bin")
        try:
            await sb.fs.download_file("/tmp/up/blob.bin")
            check("download_missing_raises", False)
        except DaytonaError as e:
            check("download_missing_raises", True, type(e).__name__)

        got = await d.get(sb.id)
        check("get", got.id == sb.id and got.labels.get("tag") == tag, got.state)
        ids = [s.id async for s in d.list(ListSandboxesQuery(labels=labels))]
        check("list_by_labels", ids == [sb.id], ids)
        await sb.set_autostop_interval(60)
        await sb.set_ttl(120)
        check("lifecycle_setters_accepted", True)
        if hasattr(sb, "refresh_activity"):  # Harbor's keepalive calls it every minute
            await sb.refresh_activity()
            check("refresh_activity", True)

        await sb.process.exec("echo kept > /root/keep.txt", timeout=30)
        await sb.stop()
        check("stop", (await d.get(sb.id)).state.value == "stopped")
        await sb.start()
        r = await sb.process.exec("cat /root/keep.txt; echo $GREETING", timeout=30)
        check("start_keeps_files", (await d.get(sb.id)).state.value == "started"
              and r.result.split("\n")[:2] == ["kept", "hello there"], repr(r.result))
    finally:
        await sb.delete()
    try:
        await d.get(sb.id)
        check("delete", False)
    except DaytonaNotFoundError:
        check("delete", True)

    sb2 = await d.create(CreateSandboxFromImageParams(
        image=Image.base("debian:bookworm-slim").run_commands("echo built-by-dockerfile > /etc/marker"),
        resources=Resources(cpu=1, memory=1, disk=2), labels=labels), timeout=900)
    r = await sb2.process.exec("cat /etc/marker", timeout=30)
    check("create_from_dockerfile", r.result.strip() == "built-by-dockerfile", repr(r.result))
    await sb2.delete()

    # an Image with local files: the SDK uploads them to the gateway's S3 endpoint (over http only with
    # client/daytona_s3_http.py, which this imports), and the pool builds the Dockerfile with them
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
    import daytona_s3_http
    daytona_s3_http.patch()
    ctx = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tmp", "ctx-%s" % tag)
    os.makedirs(os.path.join(ctx, "sub"), exist_ok=True)
    open(os.path.join(ctx, "f.txt"), "w").write("from-context")
    open(os.path.join(ctx, "sub", "run.sh"), "w").write("#!/bin/sh\necho ran\n")
    os.chmod(os.path.join(ctx, "sub", "run.sh"), 0o755)
    open(os.path.join(ctx, "Dockerfile"), "w").write("FROM debian:bookworm-slim\nCOPY f.txt /f.txt\nCOPY sub/ /opt/sub/\n")
    sb3 = await d.create(CreateSandboxFromImageParams(image=Image.from_dockerfile(os.path.join(ctx, "Dockerfile")),
                                                      labels=labels), timeout=900)
    r = await sb3.process.exec("cat /f.txt; echo; /opt/sub/run.sh", timeout=30)
    check("build_context", r.result.split() == ["from-context", "ran"], repr(r.result))
    await sb3.delete()
    await root.close()


async def suite_v2():
    from daytona import AsyncDaytona, DaytonaConfig, DaytonaNotFoundError
    from daytona.v2 import ImageBuilder, Resources

    root = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"]))
    d = root.v2
    tag = uuid.uuid4().hex[:8]
    labels = {"suite": "open-daytona-sdk-test", "tag": tag}
    t = time.time()
    sb = await d.create("debian:bookworm-slim", labels=labels, env={"GREETING": "hello there"},
                        resources=Resources(cpu=1, memory=1, disk=2), wait_seconds=900)
    check("create_from_image", bool(sb.id), "%s %.1fs state=%s" % (sb.id, time.time() - t, sb.state))
    try:
        r = await sb.exec("echo $GREETING; pwd; id -u", cwd="/tmp", execution_timeout=30)
        check("exec", r.exit_code == 0 and r.stdout.split("\n")[:3] == ["hello there", "/tmp", "0"], repr(r.stdout))
        r = await sb.exec("exit 3", execution_timeout=30)
        check("exec_rc", r.exit_code == 3, r.exit_code)
        r = await sb.exec("echo $X", env={"X": "from env"}, execution_timeout=30)
        check("exec_env", r.stdout.strip() == "from env", repr(r.stdout))
        t = time.time()
        r = await sb.exec("sleep 20", execution_timeout=2)
        check("exec_timeout", r.exit_code != 0 and time.time() - t < 15, "rc=%s reason=%s" % (r.exit_code, r.reason))
        r = await sb.exec("echo to-out; echo to-err >&2; exit 5", execution_timeout=30)
        check("exec_stdout_stderr", r.exit_code == 5 and r.stdout.strip() == "to-out" and r.stderr.strip() == "to-err",
              "rc=%s out=%r err=%r" % (r.exit_code, r.stdout, r.stderr))

        h = await sb.process.start("echo bg-out; echo bg-err >&2; sleep 1; exit 4")
        w = await h.wait(timeout=60)
        logs = await h.logs()
        check("process_start_wait_logs", w.exit_code == 4 and "bg-out" in str(logs), "rc=%s logs=%r" % (w.exit_code, logs))
        h = await sb.process.start("echo st-out; echo st-err >&2")
        chunks = [c async for c in h.stream_logs()]
        check("process_logs_stream", "st-out" in repr(chunks) and "st-err" in repr(chunks), repr(chunks)[:200])

        s = await sb.process.create_session()
        await s.run(PERSIST_1)
        r = await s.run(PERSIST_2)
        check("session_state_persists", r.stdout.split() == PERSIST_WANT, r.stdout.split())
        await s.delete()

        data = os.urandom(200000) + b"end"
        await sb.fs.write_bytes("/tmp/up/blob.bin", data)
        back = await sb.fs.read_bytes("/tmp/up/blob.bin")
        check("upload_download", back == data, "%d bytes" % len(back or b""))
        await sb.fs.mkdir("/tmp/up/dir")
        info = await sb.fs.stat("/tmp/up/blob.bin")
        check("file_info", info.size == len(data) and not info.is_dir, "size=%s" % info.size)
        names = sorted(f.name for f in (await sb.fs.list("/tmp/up")).items)
        check("list_files", names == ["blob.bin", "dir"], names)
        await sb.fs.remove("/tmp/up/blob.bin")
        try:
            await sb.fs.read_bytes("/tmp/up/blob.bin")
            check("download_missing_raises", False)
        except Exception as e:  # noqa: BLE001
            check("download_missing_raises", "NotFound" in type(e).__name__, type(e).__name__)

        got = await d.get(sb.id)
        check("get", got.id == sb.id and (got.labels or {}).get("tag") == tag, got.state)
        found = await d.search(labels=labels)
        ids = [x.id for x in found.items]
        check("list_by_labels", ids == [sb.id], ids)
        await sb.update_lifecycle_policy(idle_expiry_seconds=3600, on_idle_timeout="delete")
        check("lifecycle_setters_accepted", True)

        await sb.exec("echo kept > /root/keep.txt", execution_timeout=30)
        await sb.stop()
        check("stop", (await d.get(sb.id)).state == "stopped")
        await sb.start()
        r = await sb.exec("cat /root/keep.txt; echo $GREETING", execution_timeout=30)
        check("start_keeps_files", (await d.get(sb.id)).state == "started"
              and r.stdout.split("\n")[:2] == ["kept", "hello there"], repr(r.stdout))
    finally:
        await sb.delete()
    try:
        await d.get(sb.id)
        check("delete", False)
    except DaytonaNotFoundError:
        check("delete", True)

    sb2 = await d.create_from_build(
        ImageBuilder.from_registry("debian:bookworm-slim").run_commands("echo built-by-dockerfile > /etc/marker"),
        labels=labels, resources=Resources(cpu=1, memory=1, disk=2), wait_seconds=900, build_timeout=900)
    r = await sb2.exec("cat /etc/marker", execution_timeout=30)
    check("create_from_dockerfile", r.stdout.strip() == "built-by-dockerfile", repr(r.stdout))
    await sb2.delete()
    await root.close()


def main():
    via_root = not SDK.startswith("0.") and bool(os.environ.get("DAYTONA_V0_API_URL"))
    print("daytona SDK %s%s" % (SDK, ", 0.x suite through AsyncDaytona().v0" if via_root else ""), flush=True)
    asyncio.run(suite_v0() if SDK.startswith("0.") else suite_v0(via_root=True) if via_root else suite_v2())
    print("FAILED: %s" % ", ".join(fails) if fails else "ALL PASSED")
    return 1 if fails else 0


sys.exit(main())
