import argparse
import base64
import json
import os
import re
import sys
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
    print(f"[winrm] {msg}", flush=True)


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


def is_qemu_alive(qemu_pid):
    try:
        os.kill(qemu_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{qemu_pid}/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("State:") and line.split()[1] in ("Z", "X"):
                        return False
        except FileNotFoundError:
            return False
        except OSError:
            pass
    return True


def check_qemu_alive(qemu_pid):
    if qemu_pid is not None and not is_qemu_alive(qemu_pid):
        raise RuntimeError(f"QEMU (pid {qemu_pid}) exited unexpectedly")


def wait_for_qemu_exit(qemu_pid, timeout_sec):
    log("Waiting for VM to shut down...")
    deadline = time.monotonic() + timeout_sec
    while is_qemu_alive(qemu_pid):
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_sec:.0f}s waiting for VM to shut down"
            )
        time.sleep(1.0)


def _run_in_shell(proto, shell_id, command, arguments=(), stream=True, qemu_pid=None):
    command_id = proto.run_command(shell_id, command, arguments)
    stdout_chunks = []
    stderr_chunks = []
    try:
        while True:
            try:
                stdout, stderr, return_code, command_done = proto.get_command_output_raw(
                    shell_id, command_id
                )
            except winrm.exceptions.WinRMOperationTimeoutError:
                check_qemu_alive(qemu_pid)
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
        try:
            proto.cleanup_command(shell_id, command_id)
        except Exception:
            pass


def run_winrm_command(proto, command, arguments=(), env_vars=None, stream=True, qemu_pid=None):
    shell_id = proto.open_shell(env_vars=env_vars)
    try:
        return _run_in_shell(
            proto, shell_id, command, arguments, stream=stream, qemu_pid=qemu_pid
        )
    finally:
        try:
            proto.close_shell(shell_id)
        except Exception:
            pass


def run_ps_capture(proto, script, qemu_pid=None):
    return run_winrm_command(
        proto,
        "powershell.exe",
        ["-NoProfile", "-NonInteractive", "-EncodedCommand", ps_encode(script)],
        stream=False,
        qemu_pid=qemu_pid,
    )


def upload_bytes(proto, remote_path, data, qemu_pid=None):
    escaped_path = remote_path.replace("'", "''")
    chunks = [data[i : i + CHUNK_SIZE] for i in range(0, len(data), CHUNK_SIZE)] or [b""]
    shell_id = proto.open_shell()
    try:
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
            rc, _, err = _run_in_shell(
                proto,
                shell_id,
                "powershell.exe",
                ["-NoProfile", "-NonInteractive", "-EncodedCommand", ps_encode(ps)],
                stream=False,
                qemu_pid=qemu_pid,
            )
            if rc != 0:
                raise RuntimeError(
                    f"Failed to upload {remote_path} (chunk {idx}, rc={rc}): "
                    f"{err.decode('utf-8', 'replace')}"
                )
    finally:
        try:
            proto.close_shell(shell_id)
        except Exception:
            pass


def delete_remote_file(proto, remote_path):
    try:
        run_winrm_command(
            proto, "cmd.exe", ["/c", "del", "/f", "/q", remote_path], stream=False
        )
    except Exception:
        pass


def get_boot_time(proto, qemu_pid=None):
    rc, stdout, stderr = run_ps_capture(
        proto,
        "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')",
        qemu_pid=qemu_pid,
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
    qemu_pid=None,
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
        check_qemu_alive(qemu_pid)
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
                    boot_time = get_boot_time(probe_proto, qemu_pid=qemu_pid)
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
                        qemu_pid=qemu_pid,
                    )
                    if rc == 0 and b"ready" in stdout:
                        if log_connected:
                            log("WinRM connected.")
                        return None
                    err_msg = f"probe returned rc={rc}"
            except (*WINRM_TRANSIENT_ERRORS, RuntimeError) as exc:
                check_qemu_alive(qemu_pid)
                err_msg = f"{type(exc).__name__}: {exc}"

        if now - last_log >= 30.0:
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


def run_windows_shell(proto, prov, qemu_pid):
    env_vars = parse_env_vars(prov.get("environment_vars"))
    valid_exit_codes = prov.get("valid_exit_codes", [0])
    for content in collect_scripts(prov):
        remote_path = rf"C:\Windows\Temp\vm-step-{uuid.uuid4().hex}.cmd"
        upload_bytes(proto, remote_path, to_crlf(content).encode("utf-8"), qemu_pid=qemu_pid)
        try:
            rc, _, _ = run_winrm_command(
                proto,
                "cmd.exe",
                ["/c", remote_path],
                env_vars=env_vars,
                stream=True,
                qemu_pid=qemu_pid,
            )
        finally:
            delete_remote_file(proto, remote_path)
        if rc not in valid_exit_codes:
            raise RuntimeError(
                f"windows-shell provisioner exited with code {rc} "
                f"(valid_exit_codes={valid_exit_codes})"
            )


def run_powershell(proto, prov, qemu_pid):
    env_vars = parse_env_vars(prov.get("environment_vars"))
    valid_exit_codes = prov.get("valid_exit_codes", [0])
    for content in collect_scripts(prov):
        remote_path = rf"C:\Windows\Temp\vm-step-{uuid.uuid4().hex}.ps1"
        payload = b"\xef\xbb\xbf" + to_crlf(content).encode("utf-8")
        upload_bytes(proto, remote_path, payload, qemu_pid=qemu_pid)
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
                qemu_pid=qemu_pid,
            )
        finally:
            delete_remote_file(proto, remote_path)
        if rc not in valid_exit_codes:
            raise RuntimeError(
                f"powershell provisioner exited with code {rc} "
                f"(valid_exit_codes={valid_exit_codes})"
            )


def run_windows_restart(proto, prov, sock_path, username, password, qemu_pid):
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
            prev_boot_time = get_boot_time(proto, qemu_pid=qemu_pid)
            break
        except Exception as exc:
            check_qemu_alive(qemu_pid)
            if attempt == 4:
                raise
            log(f"Transient error querying boot time before restart ({exc}), retrying...")
            time.sleep(3.0)

    log(f"Restarting VM (LastBootUpTime={prev_boot_time})...")
    try:
        run_winrm_command(
            proto, "cmd.exe", ["/c", restart_cmd], stream=True, qemu_pid=qemu_pid
        )
    except WINRM_TRANSIENT_ERRORS:
        pass

    time.sleep(5.0)
    wait_for_winrm(
        sock_path,
        username,
        password,
        restart_timeout,
        qemu_pid=qemu_pid,
        require_boot_time_ne=prev_boot_time,
    )

    if restart_check_cmd:
        rc, _, _ = run_winrm_command(
            proto, "cmd.exe", ["/c", restart_check_cmd], stream=True, qemu_pid=qemu_pid
        )
        if rc != 0:
            raise RuntimeError(f"restart_check_command exited with code {rc}")


def run_file_provisioner(proto, prov, qemu_pid):
    direction = prov.get("direction", "upload")
    if direction != "upload":
        raise ValueError(f"Unsupported file provisioner direction: {direction!r}")
    with open(prov["source"], "rb") as f:
        data = f.read()
    upload_bytes(proto, prov["destination"], data, qemu_pid=qemu_pid)


def run_provisioners(proto, provisioners, sock_path, username, password, qemu_pid):
    for idx, prov in enumerate(provisioners):
        ptype = prov.get("type")
        log(f"Running provisioner {idx + 1}/{len(provisioners)}: {ptype}")
        if ptype == "windows-shell":
            run_windows_shell(proto, prov, qemu_pid)
        elif ptype == "powershell":
            run_powershell(proto, prov, qemu_pid)
        elif ptype == "windows-restart":
            run_windows_restart(proto, prov, sock_path, username, password, qemu_pid)
        elif ptype == "file":
            run_file_provisioner(proto, prov, qemu_pid)
        else:
            raise ValueError(f"Unsupported provisioner type: {ptype!r}")


def main():
    parser = argparse.ArgumentParser(
        description="WinRM provisioning client for a running QEMU VM"
    )
    parser.add_argument("socket", help="Path to WinRM Unix domain socket")
    parser.add_argument("provisioners", help="Path to JSON file describing provisioners")
    parser.add_argument("--username", default="vagrant")
    parser.add_argument("--password", default="vagrant")
    parser.add_argument("--timeout", default="120m")
    parser.add_argument(
        "--shutdown-command",
        default='shutdown /s /t 5 /f /d p:4:1 /c "VM Step Shutdown"',
    )
    parser.add_argument("--shutdown-timeout", default="15m")
    parser.add_argument("--qemu-pid", type=int, default=None)
    args = parser.parse_args()

    with open(args.provisioners, "r", encoding="utf-8") as f:
        provisioners = json.load(f)

    winrm_timeout = parse_duration(args.timeout)

    wait_for_winrm(
        args.socket,
        args.username,
        args.password,
        winrm_timeout,
        qemu_pid=args.qemu_pid,
    )

    # Wait briefly and re-verify once in case FirstLogonCommands restarts winrm
    # right after initial Basic auth configuration.
    time.sleep(2.0)
    wait_for_winrm(
        args.socket,
        args.username,
        args.password,
        min(60.0, winrm_timeout),
        qemu_pid=args.qemu_pid,
        log_connected=False,
    )

    proto = make_protocol(
        args.socket,
        args.username,
        args.password,
        read_timeout_sec=30,
        operation_timeout_sec=20,
    )

    run_provisioners(
        proto,
        provisioners,
        args.socket,
        args.username,
        args.password,
        args.qemu_pid,
    )

    if args.shutdown_command:
        log("Sending shutdown command...")
        try:
            run_winrm_command(
                proto,
                "cmd.exe",
                ["/c", args.shutdown_command],
                stream=True,
                qemu_pid=args.qemu_pid,
            )
        except WINRM_TRANSIENT_ERRORS:
            pass
        if args.qemu_pid is not None:
            wait_for_qemu_exit(args.qemu_pid, parse_duration(args.shutdown_timeout))


if __name__ == "__main__":
    main()
