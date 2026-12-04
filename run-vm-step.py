import base64
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET

import requests
import requests_unixsocket
import winrm
import winrm.exceptions
import winrm.transport


CHUNK_SIZE = 1500  # raw bytes per PowerShell -EncodedCommand chunk (<8191 char cmdline limit)

# Note: in pywinrm, WinRMTransportError and WinRMOperationTimeoutError inherit
# directly from Exception rather than WinRMError.
WINRM_TRANSIENT_ERRORS = (
    requests.RequestException,
    winrm.exceptions.WinRMError,
    winrm.exceptions.WinRMTransportError,
    winrm.exceptions.WinRMOperationTimeoutError,
    OSError,
    ET.ParseError,
)


def log(msg):
    print(f"[vm-step] {msg}", flush=True)


def parse_duration(val):
    if isinstance(val, (int, float)):
        return float(val)
    if not isinstance(val, str):
        raise ValueError(f"Invalid duration: {val!r}")
    s = val.strip()
    if s.isdigit():
        return float(s)
    total = 0.0
    pos = 0
    for m in re.finditer(r"(\d+(?:\.\d+)?)(ms|s|m|h)", s):
        if m.start() != pos:
            raise ValueError(f"Invalid duration string: {val!r}")
        num = float(m.group(1))
        unit = m.group(2)
        if unit == "ms":
            total += num / 1000.0
        elif unit == "s":
            total += num
        elif unit == "m":
            total += num * 60.0
        elif unit == "h":
            total += num * 3600.0
        pos = m.end()
    if pos != len(s) or pos == 0:
        raise ValueError(f"Invalid duration string: {val!r}")
    return total


def ps_encode(script):
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def to_crlf(text):
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def parse_env_vars(env_list):
    if not env_list:
        return None
    env = {}
    for item in env_list:
        key, sep, val = item.partition("=")
        if not sep:
            raise ValueError(f"Invalid environment_vars entry (expected KEY=VALUE): {item!r}")
        env[key] = val
    return env


class UnixWinRMTransport(winrm.transport.Transport):
    def build_session(self):
        session = super().build_session()
        if "http+unix://" not in session.adapters:
            session.mount(
                "http+unix://",
                requests_unixsocket.UnixAdapter(timeout=self.read_timeout_sec or 30),
            )
        return session


def make_protocol(sock_path, username, password, read_timeout_sec=30, operation_timeout_sec=20):
    encoded = urllib.parse.quote(sock_path, safe="")
    endpoint = f"http+unix://{encoded}/wsman"
    proto = winrm.Protocol(
        endpoint=endpoint,
        transport="basic",
        username=username,
        password=password,
        read_timeout_sec=read_timeout_sec,
        operation_timeout_sec=operation_timeout_sec,
        proxy=None,
    )
    proto.transport = UnixWinRMTransport(
        endpoint=endpoint,
        username=username,
        password=password,
        read_timeout_sec=read_timeout_sec,
        auth_method="basic",
        proxy=None,
    )
    return proto


def check_qemu_alive(qemu_proc):
    rc = qemu_proc.poll()
    if rc is not None:
        raise RuntimeError(f"QEMU exited unexpectedly with code {rc}")


def run_winrm_command(
    proto,
    command,
    arguments=(),
    env_vars=None,
    stream=True,
    qemu_proc=None,
):
    shell_id = proto.open_shell(env_vars=env_vars)
    command_id = None
    stdout_chunks = []
    stderr_chunks = []
    try:
        command_id = proto.run_command(shell_id, command, arguments)
        while True:
            try:
                stdout, stderr, return_code, command_done = proto.get_command_output_raw(
                    shell_id, command_id
                )
            except winrm.exceptions.WinRMOperationTimeoutError:
                if qemu_proc is not None:
                    check_qemu_alive(qemu_proc)
                continue
            if stdout:
                if stream:
                    sys.stdout.buffer.write(stdout.replace(b"\r", b""))
                    sys.stdout.buffer.flush()
                else:
                    stdout_chunks.append(stdout)
            if stderr:
                if stream:
                    sys.stderr.buffer.write(stderr.replace(b"\r", b""))
                    sys.stderr.buffer.flush()
                else:
                    stderr_chunks.append(stderr)
            if command_done:
                return return_code, b"".join(stdout_chunks), b"".join(stderr_chunks)
    finally:
        if command_id is not None:
            try:
                proto.cleanup_command(shell_id, command_id)
            except Exception:
                pass
        try:
            proto.close_shell(shell_id)
        except Exception:
            pass


def run_ps_capture(proto, script, qemu_proc=None):
    return run_winrm_command(
        proto,
        "powershell.exe",
        ["-NoProfile", "-NonInteractive", "-EncodedCommand", ps_encode(script)],
        stream=False,
        qemu_proc=qemu_proc,
    )


def upload_bytes(proto, remote_path, data, qemu_proc=None):
    escaped_path = remote_path.replace("'", "''")
    shell_id = proto.open_shell()
    try:
        if not data:
            chunks = [b""]
        else:
            chunks = [data[i : i + CHUNK_SIZE] for i in range(0, len(data), CHUNK_SIZE)]

        for idx, chunk in enumerate(chunks):
            b64 = base64.b64encode(chunk).decode("ascii")
            if idx == 0:
                ps = (
                    f"$b = [Convert]::FromBase64String('{b64}'); "
                    f"[IO.File]::WriteAllBytes('{escaped_path}', $b)"
                )
            else:
                ps = (
                    f"$b = [Convert]::FromBase64String('{b64}'); "
                    f"$fs = [IO.File]::Open('{escaped_path}', [IO.FileMode]::Append); "
                    f"try {{ $fs.Write($b, 0, $b.Length) }} finally {{ $fs.Close() }}"
                )
            cmd_id = proto.run_command(
                shell_id,
                "powershell.exe",
                ["-NoProfile", "-NonInteractive", "-EncodedCommand", ps_encode(ps)],
            )
            try:
                stdout_buf, stderr_buf = [], []
                while True:
                    try:
                        out, err, rc, done = proto.get_command_output_raw(shell_id, cmd_id)
                    except winrm.exceptions.WinRMOperationTimeoutError:
                        if qemu_proc is not None:
                            check_qemu_alive(qemu_proc)
                        continue
                    if out:
                        stdout_buf.append(out)
                    if err:
                        stderr_buf.append(err)
                    if done:
                        if rc != 0:
                            raise RuntimeError(
                                f"Failed to upload {remote_path} (chunk {idx}, rc={rc}): "
                                f"{b''.join(stderr_buf).decode('utf-8', 'replace')}"
                            )
                        break
            finally:
                try:
                    proto.cleanup_command(shell_id, cmd_id)
                except Exception:
                    pass
    finally:
        try:
            proto.close_shell(shell_id)
        except Exception:
            pass


def delete_remote_file(proto, remote_path):
    try:
        run_winrm_command(
            proto,
            "cmd.exe",
            ["/c", "del", "/f", "/q", remote_path],
            stream=False,
        )
    except Exception:
        pass


def get_boot_time(proto, qemu_proc=None):
    rc, stdout, stderr = run_ps_capture(
        proto,
        "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')",
        qemu_proc=qemu_proc,
    )
    if rc != 0:
        raise RuntimeError(
            f"Failed to query LastBootUpTime (rc={rc}): {stderr.decode('utf-8', 'replace')}"
        )
    return stdout.decode("utf-8", "replace").strip()


def wait_for_winrm(
    sock_path,
    username,
    password,
    timeout_sec,
    qemu_proc,
    debug=False,
    require_boot_time_ne=None,
    log_connected=True,
):
    probe_proto = make_protocol(
        sock_path, username, password, read_timeout_sec=15, operation_timeout_sec=10
    )
    deadline = time.monotonic() + timeout_sec
    last_log = 0.0
    attempt = 0

    while True:
        check_qemu_alive(qemu_proc)
        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError(f"Timed out after {timeout_sec:.0f}s waiting for WinRM")

        attempt += 1
        err_msg = None
        if not os.path.exists(sock_path):
            err_msg = f"socket {sock_path} not created yet"
        else:
            try:
                if require_boot_time_ne is not None:
                    boot_time = get_boot_time(probe_proto, qemu_proc=qemu_proc)
                    if boot_time and boot_time != require_boot_time_ne:
                        if log_connected:
                            log(f"WinRM ready after restart (LastBootUpTime={boot_time})")
                        return boot_time
                    err_msg = f"guest has not restarted yet (LastBootUpTime={boot_time})"
                else:
                    rc, stdout, _ = run_winrm_command(
                        probe_proto,
                        "cmd.exe",
                        ["/c", "echo", "ready"],
                        stream=False,
                        qemu_proc=qemu_proc,
                    )
                    if rc == 0 and b"ready" in stdout:
                        if log_connected:
                            log("WinRM connected.")
                        return None
                    err_msg = f"probe returned rc={rc}"
            except (*WINRM_TRANSIENT_ERRORS, RuntimeError) as exc:
                # Re-raise immediately if QEMU itself exited
                check_qemu_alive(qemu_proc)
                err_msg = f"{type(exc).__name__}: {exc}"

        if debug or (now - last_log >= 30.0):
            remaining = max(0.0, deadline - now)
            log(f"Waiting for WinRM (attempt {attempt}, {remaining:.0f}s left): {err_msg}")
            last_log = now

        time.sleep(3.0)


def collect_scripts(prov):
    scripts = []
    if prov.get("script"):
        with open(prov["script"], "r", encoding="utf-8") as f:
            scripts.append(f.read())
    for path in prov.get("scripts") or []:
        with open(path, "r", encoding="utf-8") as f:
            scripts.append(f.read())
    if prov.get("inline"):
        scripts.append("\n".join(prov["inline"]))
    if not scripts:
        raise ValueError(f"Provisioner {prov.get('type')!r} has no inline, script, or scripts")
    return scripts


def run_windows_shell(proto, prov, qemu_proc):
    env_vars = parse_env_vars(prov.get("environment_vars"))
    valid_exit_codes = prov.get("valid_exit_codes", [0])
    for content in collect_scripts(prov):
        remote_path = rf"C:\Windows\Temp\vm-step-{uuid.uuid4().hex}.cmd"
        payload = to_crlf(content).encode("utf-8")
        upload_bytes(proto, remote_path, payload, qemu_proc=qemu_proc)
        try:
            rc, _, _ = run_winrm_command(
                proto,
                "cmd.exe",
                ["/c", remote_path],
                env_vars=env_vars,
                stream=True,
                qemu_proc=qemu_proc,
            )
        finally:
            delete_remote_file(proto, remote_path)
        if rc not in valid_exit_codes:
            raise RuntimeError(
                f"windows-shell provisioner exited with code {rc} "
                f"(valid_exit_codes={valid_exit_codes})"
            )


def run_powershell(proto, prov, qemu_proc):
    env_vars = parse_env_vars(prov.get("environment_vars"))
    valid_exit_codes = prov.get("valid_exit_codes", [0])
    for content in collect_scripts(prov):
        remote_path = rf"C:\Windows\Temp\vm-step-{uuid.uuid4().hex}.ps1"
        payload = b"\xef\xbb\xbf" + to_crlf(content).encode("utf-8")
        upload_bytes(proto, remote_path, payload, qemu_proc=qemu_proc)
        wrapper = (
            "if (Test-Path variable:global:ProgressPreference) { $ProgressPreference = 'SilentlyContinue' }; "
            "$LASTEXITCODE = 0; "
            f"{remote_path}; "
            "if ($LASTEXITCODE) { exit $LASTEXITCODE } "
            "elseif (-not $?) { exit 1 } "
            "else { exit 0 }"
        )
        try:
            rc, _, _ = run_winrm_command(
                proto,
                "powershell.exe",
                [
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    f'"{wrapper}"',
                ],
                env_vars=env_vars,
                stream=True,
                qemu_proc=qemu_proc,
            )
        finally:
            delete_remote_file(proto, remote_path)
        if rc not in valid_exit_codes:
            raise RuntimeError(
                f"powershell provisioner exited with code {rc} "
                f"(valid_exit_codes={valid_exit_codes})"
            )


def run_windows_restart(proto, prov, sock_path, username, password, qemu_proc, debug):
    restart_cmd = prov.get(
        "restart_command", 'shutdown /r /f /t 5 /d p:4:1 /c "VM Step Restart"'
    )
    restart_timeout = parse_duration(prov.get("restart_timeout", "15m"))
    restart_check_cmd = prov.get("restart_check_command")

    # Query current boot timestamp before triggering restart so we can verify
    # that the VM actually rebooted rather than reconnecting before shutdown.
    prev_boot_time = None
    for attempt in range(5):
        try:
            prev_boot_time = get_boot_time(proto, qemu_proc=qemu_proc)
            break
        except Exception as exc:
            check_qemu_alive(qemu_proc)
            if attempt == 4:
                raise
            log(f"Transient error querying boot time before restart ({exc}), retrying...")
            time.sleep(3.0)

    log(f"Restarting VM (LastBootUpTime={prev_boot_time})...")
    try:
        run_winrm_command(
            proto, "cmd.exe", ["/c", restart_cmd], stream=True, qemu_proc=qemu_proc
        )
    except WINRM_TRANSIENT_ERRORS as exc:
        # Connection drop during reboot is expected if restart_command restarts immediately
        if debug:
            log(f"Connection dropped during restart command (expected): {exc}")

    time.sleep(5.0)
    wait_for_winrm(
        sock_path,
        username,
        password,
        restart_timeout,
        qemu_proc,
        debug=debug,
        require_boot_time_ne=prev_boot_time,
    )

    if restart_check_cmd:
        rc, _, _ = run_winrm_command(
            proto, "cmd.exe", ["/c", restart_check_cmd], stream=True, qemu_proc=qemu_proc
        )
        if rc != 0:
            raise RuntimeError(f"restart_check_command exited with code {rc}")


def run_file_provisioner(proto, prov, qemu_proc):
    direction = prov.get("direction", "upload")
    if direction != "upload":
        raise ValueError(f"Unsupported file provisioner direction: {direction!r}")
    source = prov["source"]
    destination = prov["destination"]
    with open(source, "rb") as f:
        data = f.read()
    upload_bytes(proto, destination, data, qemu_proc=qemu_proc)


def run_provisioners(proto, provisioners, sock_path, username, password, qemu_proc, debug):
    for idx, prov in enumerate(provisioners):
        ptype = prov.get("type")
        log(f"Running provisioner {idx + 1}/{len(provisioners)}: {ptype}")
        if ptype == "windows-shell":
            run_windows_shell(proto, prov, qemu_proc)
        elif ptype == "powershell":
            run_powershell(proto, prov, qemu_proc)
        elif ptype == "windows-restart":
            run_windows_restart(
                proto, prov, sock_path, username, password, qemu_proc, debug
            )
        elif ptype == "file":
            run_file_provisioner(proto, prov, qemu_proc)
        else:
            raise ValueError(f"Unsupported provisioner type: {ptype!r}")


def shutdown_vm(proto, shutdown_cmd, shutdown_timeout, qemu_proc, debug):
    log("Shutting down VM...")
    try:
        run_winrm_command(
            proto, "cmd.exe", ["/c", shutdown_cmd], stream=True, qemu_proc=qemu_proc
        )
    except WINRM_TRANSIENT_ERRORS as exc:
        if debug:
            log(f"Connection closed during shutdown command (expected): {exc}")

    try:
        rc = qemu_proc.wait(timeout=shutdown_timeout)
    except subprocess.TimeoutExpired:
        raise TimeoutError(
            f"VM did not shut down within {shutdown_timeout:.0f}s"
        ) from None

    if rc != 0:
        raise RuntimeError(f"QEMU exited with non-zero code {rc} during shutdown")
    log("VM shut down cleanly.")


def choose_winrm_socket_path():
    # QEMU hostfwd=unix:... requires an absolute path, and Linux sun_path is max 107 bytes.
    candidate = os.path.abspath("winrm.sock")
    if len(candidate.encode("utf-8")) <= 100:
        return candidate, None
    tmpdir = tempfile.mkdtemp(prefix="vm-step-")
    return os.path.join(tmpdir, "winrm.sock"), tmpdir


def main():
    if len(sys.argv) != 2:
        sys.exit(f"Usage: {sys.argv[0]} <config.json>")

    with open(sys.argv[1], "r", encoding="utf-8") as f:
        cfg = json.load(f)

    debug = bool(cfg.get("debug", False))
    headless = bool(cfg.get("headless", True))
    name = cfg["name"]
    winrm_cfg = cfg["winrm"]
    username = winrm_cfg["username"]
    password = winrm_cfg["password"]
    winrm_timeout = parse_duration(winrm_cfg.get("timeout", "120m"))
    shutdown_cmd = cfg.get(
        "shutdownCommand", 'shutdown /s /t 5 /f /d p:4:1 /c "VM Step Shutdown"'
    )
    shutdown_timeout = parse_duration(cfg.get("shutdownTimeout", "15m"))
    provisioners = cfg.get("provisioners", [])

    cores_env = os.environ.get("NIX_BUILD_CORES", "1")
    cores = int(cores_env) if cores_env.isdigit() and int(cores_env) > 0 else (os.cpu_count() or 1)

    winrm_sock, tmp_sock_dir = choose_winrm_socket_path()
    for stale in (winrm_sock, "vnc.socket"):
        if os.path.exists(stale):
            os.unlink(stale)

    qemu_cmd = [
        "qemu-system-x86_64",
        "-name",
        name,
        "-smp",
        f"cores={cores},sockets=1,threads=1",
        "-netdev",
        f"user,id=net0,hostfwd=unix:{winrm_sock}-:5985",
        "-device",
        "virtio-net-pci,netdev=net0",
    ]
    if headless:
        qemu_cmd += ["-vnc", "unix:vnc.socket"]
    qemu_cmd += cfg["qemuArgs"]

    if debug:
        log(f"QEMU command: {' '.join(qemu_cmd)}")
    else:
        log(f"Starting QEMU ({name}, {cores} cores, WinRM socket: {winrm_sock})...")

    qemu_proc = subprocess.Popen(qemu_cmd)

    def handle_signal(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        wait_for_winrm(
            winrm_sock,
            username,
            password,
            winrm_timeout,
            qemu_proc,
            debug=debug,
        )

        # Wait briefly and re-verify once in case FirstLogonCommands restarts winrm
        # right after initial Basic auth configuration.
        time.sleep(2.0)
        wait_for_winrm(
            winrm_sock,
            username,
            password,
            min(60.0, winrm_timeout),
            qemu_proc,
            debug=debug,
            log_connected=False,
        )

        proto = make_protocol(
            winrm_sock,
            username,
            password,
            read_timeout_sec=30,
            operation_timeout_sec=20,
        )

        run_provisioners(
            proto,
            provisioners,
            winrm_sock,
            username,
            password,
            qemu_proc,
            debug=debug,
        )

        shutdown_vm(proto, shutdown_cmd, shutdown_timeout, qemu_proc, debug=debug)
    finally:
        if qemu_proc.poll() is None:
            log("Terminating QEMU...")
            qemu_proc.terminate()
            try:
                qemu_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log("Killing QEMU...")
                qemu_proc.kill()
                qemu_proc.wait()
        if os.path.exists(winrm_sock):
            try:
                os.unlink(winrm_sock)
            except OSError:
                pass
        if tmp_sock_dir is not None:
            try:
                os.rmdir(tmp_sock_dir)
            except OSError:
                pass


if __name__ == "__main__":
    main()
