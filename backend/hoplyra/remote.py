from __future__ import annotations

import io
import ipaddress
import os
import posixpath
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import paramiko

from hoplyra.deploy_log import publish_current, _redact
from hoplyra.host_setup import ensure_host_ready, get_runtime_info, container_runtime_ready

_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain"})
_SSH_CONNECT_ATTEMPTS = 5
_SSH_MAX_INFLIGHT = 4
_SSH_GATE = threading.BoundedSemaphore(_SSH_MAX_INFLIGHT)


def is_local_host(host: str) -> bool:
    h = host.strip().lower()
    if h in _LOCAL_NAMES or h == "::1":
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or ip.is_link_local or ip.is_unspecified
    except ValueError:
        return False


@dataclass
class ServerTarget:
    host: str
    port: int
    username: str
    auth_type: str = "password"
    auth_secret: str | None = None
    host_fingerprint: str | None = None

    @property
    def is_local(self) -> bool:
        return is_local_host(self.host)


class _TofuHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    def __init__(self, target: ServerTarget) -> None:
        self.target = target

    def missing_host_key(self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey) -> None:
        import base64
        import hashlib

        digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")
        fp = f"SHA256:{digest}"
        expected = (self.target.host_fingerprint or "").strip()
        if expected and expected != fp:
            raise paramiko.SSHException(
                f"SSH host key mismatch for {self.target.host}: expected {expected}, got {fp}"
            )
        if not expected:
            self.target.host_fingerprint = fp
            try:
                from hoplyra.db import connect

                with connect() as conn:
                    conn.execute(
                        "UPDATE servers SET host_fingerprint = ? "
                        "WHERE host = ? AND port = ? AND (host_fingerprint IS NULL OR host_fingerprint = '')",
                        (fp, self.target.host, self.target.port),
                    )
                    conn.commit()
            except Exception:
                pass


class _PasswordOnlyAuth:

    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password

    def authenticate(self, transport: paramiko.Transport) -> None:
        transport.auth_password(self.username, self.password)


def _ssh_timeouts() -> tuple[float, float, float]:
    if sys.platform == "win32":
        return 30.0, 60.0, 30.0
    return 25.0, 60.0, 25.0


def _open_tcp_socket(host: str, port: int, *, timeout: float) -> socket.socket:
    errors: list[OSError] = []
    families = (socket.AF_INET, socket.AF_UNSPEC)

    for family in families:
        try:
            infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
        except OSError as exc:
            errors.append(exc)
            continue
        for info in infos:
            fam, socktype, proto, _, addr = info
            sock = socket.socket(fam, socktype, proto)
            sock.settimeout(timeout)
            try:
                sock.connect(addr)
                return sock
            except OSError as exc:
                errors.append(exc)
                sock.close()

    if errors:
        raise errors[-1]
    raise OSError(f"Cannot connect to {host}:{port}")


def load_private_key(key_text: str) -> paramiko.PKey:
    """Parse an unencrypted OpenSSH/PEM private key without logging key material."""
    cleaned = (key_text or "").strip()
    if not cleaned:
        raise ValueError("SSH private key is required")
    last_exc: Exception | None = None
    for key_cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return key_cls.from_private_key(io.StringIO(cleaned))
        except paramiko.PasswordRequiredException as exc:
            raise ValueError("Encrypted private keys with passphrase are not supported") from exc
        except Exception as exc:
            last_exc = exc
    raise ValueError("Invalid SSH private key format") from last_exc


def _connect_kwargs(target: ServerTarget) -> dict:
    connect_timeout, banner_timeout, auth_timeout = _ssh_timeouts()
    base = {
        "hostname": target.host,
        "port": target.port,
        "username": target.username,
        "timeout": connect_timeout,
        "banner_timeout": banner_timeout,
        "auth_timeout": auth_timeout,
    }
    auth_type = (target.auth_type or "password").lower()
    if auth_type == "key":
        if not target.auth_secret:
            raise ValueError("SSH private key is required")
        return {
            **base,
            "pkey": load_private_key(target.auth_secret),
            "allow_agent": False,
            "look_for_keys": False,
        }
    if auth_type == "agent":
        return {
            **base,
            "allow_agent": True,
            "look_for_keys": True,
        }
    if not target.auth_secret:
        raise ValueError("SSH password is required")
    return {
        **base,
        "auth_strategy": _PasswordOnlyAuth(target.username, target.auth_secret),
        "allow_agent": False,
        "look_for_keys": False,
    }


def _friendly_ssh_error(exc: Exception, *, username: str = "root", host: str = "") -> str:
    msg = str(exc).strip()[:500]
    lower = msg.lower()
    if "banner" in lower or "eof" in lower:
        hint_host = host or "<IP>"
        platform_hint = (
            "разрешите hoplyra-backend.exe в брандмауэре Windows"
            if sys.platform == "win32"
            else "проверьте доступность SSH с этой машины"
        )
        return (
            f"{msg}. Проверьте IP и SSH-порт, {platform_hint} "
            f"и проверьте доступ: ssh {username}@{hint_host}"
        )
    return msg


def _is_transient_ssh_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(token in msg for token in ("banner", "eof", "timed out", "timeout", "connection reset"))


def _connect_ssh_once(client: paramiko.SSHClient, target: ServerTarget) -> None:
    kwargs = _connect_kwargs(target)
    connect_timeout = float(kwargs.pop("timeout"))
    banner_timeout = float(kwargs.pop("banner_timeout"))
    auth_timeout = float(kwargs.pop("auth_timeout"))
    sock = _open_tcp_socket(target.host, target.port, timeout=connect_timeout)
    client.connect(
        timeout=connect_timeout,
        banner_timeout=banner_timeout,
        auth_timeout=auth_timeout,
        sock=sock,
        **kwargs,
    )


def _sshpass_available() -> bool:
    if sys.platform == "win32":
        return False
    return shutil.which("sshpass") is not None and shutil.which("ssh") is not None


def _ssh_subprocess_available(target: ServerTarget) -> bool:
    if sys.platform == "win32":
        return False
    if (target.auth_type or "password").lower() == "password":
        return _sshpass_available()
    return shutil.which("ssh") is not None


def _run_ssh_subprocess(target: ServerTarget, command: str, timeout: int) -> tuple[int, str, str]:
    auth_type = (target.auth_type or "password").lower()
    common_ssh = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        f"ConnectTimeout={min(max(timeout, 5), 30)}",
        "-p",
        str(target.port),
    ]
    dest = f"{target.username}@{target.host}"
    key_path: str | None = None
    try:
        if auth_type == "key":
            if not target.auth_secret:
                raise ValueError("SSH private key is required")
            fd, key_path = tempfile.mkstemp(prefix="hoplyra-key-", suffix=".pem")
            os.chmod(key_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(target.auth_secret.strip() + "\n")
            cmd = [*common_ssh, "-o", "BatchMode=yes", "-i", key_path, dest, command]
            env = None
        elif auth_type == "agent":
            cmd = [*common_ssh, "-o", "BatchMode=yes", dest, command]
            env = None
        else:
            if not target.auth_secret:
                raise ValueError("SSH password is required")
            cmd = [
                "sshpass",
                "-e",
                *common_ssh,
                "-o",
                "BatchMode=no",
                "-o",
                "PreferredAuthentications=password,keyboard-interactive",
                dest,
                command,
            ]
            env = {**os.environ, "SSHPASS": target.auth_secret}
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    finally:
        if key_path:
            try:
                os.unlink(key_path)
            except OSError:
                pass


@contextmanager
def ssh_client(target: ServerTarget) -> Iterator[paramiko.SSHClient]:
    if target.is_local:
        raise ValueError("ssh_client cannot be used for local targets")

    last_exc: Exception | None = None
    with _SSH_GATE:
        for attempt in range(_SSH_CONNECT_ATTEMPTS):
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(_TofuHostKeyPolicy(target))
            try:
                _connect_ssh_once(client, target)
            except (TimeoutError, paramiko.SSHException, OSError) as exc:
                last_exc = exc
                try:
                    client.close()
                except Exception:
                    pass
                if attempt + 1 < _SSH_CONNECT_ATTEMPTS and _is_transient_ssh_error(exc):
                    time.sleep(min(3.0 * (attempt + 1), 12.0))
                    continue
                raise
            try:
                yield client
            finally:
                client.close()
            return
    if last_exc is not None:
        raise last_exc


def describe_command(cmd: str) -> str | None:
    """Only describe an allowlisted executable/subcommand; never echo arguments."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    if len(words) < 2:
        return None
    allowed = {
        "podman": {"build", "pull", "load", "compose", "restart", "rm", "exec", "ps"},
        "docker": {"build", "pull", "load", "compose", "restart", "rm", "exec", "ps"},
        "podman-compose": {"up", "down", "build", "pull"},
        "docker-compose": {"up", "down", "build", "pull"},
        "apt-get": {"update", "install"},
        "ip": {"route", "rule", "link", "addr"},
        "iptables": {"-A", "-I", "-D", "-C", "-t"},
        "ip6tables": {"-A", "-I", "-D", "-C", "-t"},
        "awg-quick": {"up", "down"},
        "wg-quick": {"up", "down"},
        "systemctl": {"restart", "reload", "start", "stop", "status"},
    }
    if words[1] not in allowed.get(words[0], set()):
        return None
    return " ".join(words[:2])


def format_command_for_log(cmd: str) -> str:
    """Format and sanitize any executed shell command for live deploy logs."""
    cleaned = (cmd or "").strip()
    if not cleaned:
        return ""

    if "<< 'EOF'" in cleaned or "<< EOF" in cleaned or "\n" in cleaned:
        if "HOST_AWG" in cleaned or ("apt-get install" in cleaned and "amneziawg" in cleaned):
            return "bash -s (host AmneziaWG installer)"
        if "hoplyra-setup" in cleaned:
            return "bash /tmp/hoplyra-setup.sh (host setup)"
        first_line = cleaned.splitlines()[0]
        return _redact(first_line[:60]) + " (...)"

    cleaned = re.sub(r">/dev/null\s*2>&1", "", cleaned)
    cleaned = re.sub(r"&>/dev/null", "", cleaned)
    cleaned = re.sub(r"2>/dev/null", "", cleaned)
    cleaned = re.sub(r">/dev/null", "", cleaned)
    cleaned = re.sub(r"2>&1", "", cleaned)
    cleaned = re.sub(r"\|\|\s*true\b", "", cleaned)
    cleaned = re.sub(r"&&\s*echo\s+ok\b", "", cleaned)
    cleaned = re.sub(r"&&\s*echo\s+yes\b", "", cleaned)
    cleaned = re.sub(r"\bcommand\s+-v\b", "which", cleaned)

    cd_match = re.match(r"^cd\s+[^\&]+\s*&&\s*(.*)$", cleaned)
    if cd_match:
        cleaned = cd_match.group(1).strip()

    # Strip entire instance directory prefix BEFORE _redact so UUIDs are not mangled
    cleaned = re.sub(r"/opt/(?:hoplyra|chainvault)/instances/[a-zA-Z0-9_-]+/", "", cleaned)

    # Strip outer parentheses ONLY if fully balanced around the whole command
    if cleaned.startswith("(") and cleaned.endswith(")"):
        depth = 0
        enclosed = True
        for ch in cleaned[:-1]:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    enclosed = False
                    break
        if enclosed and depth == 1:
            cleaned = cleaned[1:-1].strip()

    cleaned = _redact(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.strip(";").strip()

    if len(cleaned) > 130:
        cleaned = cleaned[:127] + "..."
    return cleaned


class UploadOutcomeUnknownError(OSError):
    """Raised when an atomic rename outcome could not be confirmed due to connection/channel failure."""


class RemoteRunner:
    def __init__(self, target: ServerTarget) -> None:
        self.target = target

    def run(self, command: str, timeout: int = 300, retries: int = 3, *, silent: bool = False) -> tuple[int, str, str]:
        cmd_desc = None if silent else format_command_for_log(command)
        if cmd_desc:
            publish_current(f"Running '{cmd_desc}'", stage="exec")

        def _log_result(code: int, out: str, err: str) -> None:
            if not cmd_desc:
                return
            if code == 0:
                out_stripped = out.strip()
                if out_stripped and "\n" not in out_stripped and len(out_stripped) <= 80:
                    publish_current(f"-> {out_stripped}", stage="exec")
                else:
                    publish_current("-> OK (exit 0)", stage="exec")
            else:
                is_probe = "|| true" in command or command.strip().startswith(("test ", "grep ", "which ", "command -v "))
                if not is_probe:
                    err_line = (err or out or "unknown error").strip().splitlines()[-1] if (err or out) else f"exit {code}"
                    publish_current(f"Command failed (exit {code}): {_redact(err_line)[:150]}", stage="exec", level="warn")

        if self.target.is_local:
            proc = subprocess.run(
                ["bash", "-lc", command],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            _log_result(proc.returncode, proc.stdout, proc.stderr)
            return proc.returncode, proc.stdout, proc.stderr

        last_exc: Exception | None = None
        for attempt in range(max(1, retries)):
            submitted = False
            try:
                with ssh_client(self.target) as client:
                    submitted = True  # Delivery may be uncertain even if exec_command raises.
                    _, stdout, stderr = client.exec_command(command, timeout=timeout)
                    out = stdout.read().decode(errors="replace")
                    err = stderr.read().decode(errors="replace")
                    code = stdout.channel.recv_exit_status()
                    _log_result(code, out, err)
                    return code, out, err
            except (TimeoutError, paramiko.SSHException, OSError) as exc:
                if submitted:
                    if cmd_desc:
                        publish_current(f"Command error: {str(exc)[:120]}", stage="exec", level="error")
                    raise RuntimeError("SSH command outcome unknown after submission; not retried") from exc
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(min(5 * (attempt + 1), 15))
                    continue

        if _ssh_subprocess_available(self.target):
            try:
                res = _run_ssh_subprocess(self.target, command, timeout=timeout)
                _log_result(res[0], res[1], res[2])
                return res
            except (TimeoutError, OSError, subprocess.SubprocessError) as exc:
                last_exc = exc

        assert last_exc is not None
        raise last_exc

    def read_bytes(self, remote_path: str) -> bytes:
        if self.target.is_local:
            return Path(remote_path).read_bytes()
        with ssh_client(self.target) as client:
            sftp = client.open_sftp()
            try:
                with sftp.file(remote_path, "rb") as f:
                    return f.read()
            finally:
                sftp.close()

    def upload_text(self, remote_path: str, content: str, mode: int = 0o600) -> None:
        filename = remote_path.rsplit("/", 1)[-1]
        expected_bytes = content.encode("utf-8")
        publish_current(f"Writing configuration {filename} ({len(content)} bytes)", stage="config")
        if self.target.is_local:
            p = Path(remote_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=p.parent,
                    prefix=f".{filename}.tmp.",
                    delete=False,
                ) as f:
                    tmp_path = f.name
                    f.write(expected_bytes)
                    f.flush()
                if Path(tmp_path).read_bytes() != expected_bytes:
                    raise OSError(f"Uploaded temp file verification failed for {remote_path}")
                if mode != 0o600:
                    os.chmod(tmp_path, mode)
                os.replace(tmp_path, p)
            except Exception:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise
            return

        parent = posixpath.dirname(remote_path)
        tmp_name = f".{filename}.tmp.{secrets.token_hex(8)}"
        tmp_remote_path = posixpath.join(parent, tmp_name) if parent else tmp_name
        rename_submitted = False
        with ssh_client(self.target) as client:
            sftp = client.open_sftp()
            try:
                if parent:
                    try:
                        sftp.stat(parent)
                    except FileNotFoundError:
                        mkdir_remote(self, parent)
                try:
                    with sftp.file(tmp_remote_path, "wx") as f:
                        sftp.chmod(tmp_remote_path, 0o600)
                        f.write(expected_bytes)
                        f.flush()
                    # Paramiko SFTPFile._close() swallows IOError/EOFError from CMD_CLOSE;
                    # re-read after closing to verify integrity before publishing.
                    with sftp.file(tmp_remote_path, "rb") as vf:
                        actual_bytes = vf.read()
                    if actual_bytes != expected_bytes:
                        raise OSError(
                            f"Uploaded temp file verification failed for {remote_path}: "
                            f"expected {len(expected_bytes)} bytes, got {len(actual_bytes)}"
                        )
                    if mode != 0o600:
                        sftp.chmod(tmp_remote_path, mode)
                    rename_submitted = True
                    sftp.posix_rename(tmp_remote_path, remote_path)
                except Exception as exc:
                    try:
                        sftp.remove(tmp_remote_path)
                    except Exception:
                        pass
                    if rename_submitted:
                        raise UploadOutcomeUnknownError(
                            f"Atomic rename outcome unknown for {remote_path}: {exc}"
                        ) from exc
                    raise
            finally:
                sftp.close()

    def upload_file(self, remote_path: str, local_path: Path | str, *, mode: int = 0o600) -> None:
        src = Path(local_path)
        if not src.is_file():
            raise FileNotFoundError(str(src))

        filename = remote_path.rsplit("/", 1)[-1]
        publish_current(f"Uploading file {filename} ({src.stat().st_size} bytes)", stage="config")

        if self.target.is_local:
            dst = Path(remote_path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            dst.chmod(mode)
            return

        parent = remote_path.rsplit("/", 1)[0]
        with ssh_client(self.target) as client:
            sftp = client.open_sftp()
            try:
                sftp.stat(parent)
            except FileNotFoundError:
                mkdir_remote(self, parent)
            sftp.put(str(src), remote_path)
            sftp.chmod(remote_path, mode)
            sftp.close()


def test_ssh_auth(target: ServerTarget) -> tuple[bool, str | None]:
    if target.is_local:
        return True, None
    try:
        runner = RemoteRunner(target)
        code, out, err = runner.run("echo HOPLYRA_OK", timeout=30)
        if code == 0 and "HOPLYRA_OK" in out:
            return True, None
        detail = (err or out or "SSH authentication failed").strip()
        return False, detail[:500]
    except Exception as exc:
        if _ssh_subprocess_available(target) and _is_transient_ssh_error(exc):
            try:
                code, out, err = _run_ssh_subprocess(target, "echo HOPLYRA_OK", timeout=30)
                if code == 0 and "HOPLYRA_OK" in out:
                    return True, None
                detail = (err or out or "SSH authentication failed").strip()
                return False, detail[:500]
            except Exception as fallback_exc:
                exc = fallback_exc
        msg = _friendly_ssh_error(exc, username=target.username, host=target.host)
        if "Private key" in msg or "encrypted" in msg.lower():
            return False, "Укажите пароль SSH пользователя (root), не ключ."
        return False, msg


def measure_tcp_latency(host: str, port: int = 22, timeout: float = 10.0) -> int | None:
    try:
        start = time.perf_counter()
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.close()
        return max(1, round((time.perf_counter() - start) * 1000))
    except OSError:
        return None


def probe_server(target: ServerTarget) -> dict:
    latency_ms: int | None = None if target.is_local else measure_tcp_latency(target.host, target.port)
    os_info: str | None = None
    podman_version: str | None = None
    message: str | None = None
    status = "online"

    try:
        if latency_ms is None and not target.is_local:
            raise OSError(f"Порт {target.port} недоступен")

        ssh_ok, ssh_err = test_ssh_auth(target)
        if not ssh_ok:
            return {
                "status": "offline",
                "latencyMs": latency_ms,
                "os": None,
                "podmanVersion": None,
                "message": ssh_err or "SSH недоступен",
                "lastSeen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

        runner = RemoteRunner(target)
        code, out, _ = runner.run("uname -sr 2>/dev/null || head -1 /etc/os-release")
        if code == 0:
            os_info = out.strip().split("\n")[0][:120]

        if container_runtime_ready(runner):
            podman_version = get_runtime_info(runner)
        else:
            message = "Контейнерный runtime не установлен — будет установлен при деплое или ping"
            status = "online"

    except OSError as exc:
        status = "offline"
        latency_ms = None
        message = f"Порт {target.port} недоступен: {exc}"
    except Exception as exc:
        status = "offline"
        message = str(exc)[:500]

    return {
        "status": status,
        "latencyMs": latency_ms,
        "os": os_info,
        "podmanVersion": podman_version,
        "message": message,
        "lastSeen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def prepare_host(runner: RemoteRunner) -> None:
    ensure_host_ready(runner)


def ensure_podman(runner: RemoteRunner) -> None:
    publish_current("Verifying container runtime environment", stage="runtime")
    ensure_host_ready(runner)
    if not container_runtime_ready(runner):
        raise RuntimeError("Podman/Docker Compose unavailable after host setup")


def detect_wan_iface_script() -> str:
    return "$(ip -4 route show default 2>/dev/null | awk '/default/ {print $5; exit}')"


def shell_path(path: str) -> str:
    return shlex.quote(path)


def mkdir_remote(runner: RemoteRunner, path: str) -> None:
    runner.run(f"mkdir -p {shell_path(path)} && chmod 700 {shell_path(path)}")


def wan_wg_forward_up_cmd(wg_iface: str = "wg0") -> str:
    wan = detect_wan_iface_script()
    return (
        f"WAN={wan}; "
        f'[ -n "$WAN" ] && (iptables -C FORWARD -i "$WAN" -o {wg_iface} -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || '
        f'iptables -I FORWARD 2 -i "$WAN" -o {wg_iface} -m state --state RELATED,ESTABLISHED -j ACCEPT); true'
    )


def wan_wg_forward_down_cmd(wg_iface: str = "wg0") -> str:
    wan = detect_wan_iface_script()
    return (
        f"WAN={wan}; "
        f'[ -n "$WAN" ] && iptables -D FORWARD -i "$WAN" -o {wg_iface} -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || true'
    )


def nat_postup(subnet: str, iface_var: str = detect_wan_iface_script()) -> str:
    return (
        f"sysctl -w net.ipv4.ip_forward=1 2>/dev/null || true; "
        f"sysctl -w net.ipv4.conf.%i.rp_filter=0 2>/dev/null || true; "
        "sysctl -w net.ipv4.conf.all.rp_filter=2 2>/dev/null || true; "
        "sysctl -w net.ipv4.conf.default.rp_filter=2 2>/dev/null || true; "
        "iptables -t mangle -A FORWARD -i %i -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu; "
        "iptables -t mangle -A FORWARD -o %i -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu; "
        f"WAN={iface_var}; "
        f"if [ -n \"$WAN\" ]; then iptables -t nat -C POSTROUTING -s {subnet} -o \"$WAN\" -j MASQUERADE 2>/dev/null || "
        f"iptables -t nat -A POSTROUTING -s {subnet} -o \"$WAN\" -j MASQUERADE; fi; "
        f"iptables -C FORWARD -i %i -j ACCEPT 2>/dev/null || iptables -A FORWARD -i %i -j ACCEPT; "
        f"iptables -C FORWARD -o %i -j ACCEPT 2>/dev/null || iptables -A FORWARD -o %i -j ACCEPT; "
        f"if [ -n \"$WAN\" ]; then iptables -C FORWARD -i \"$WAN\" -o %i -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || "
        f"iptables -A FORWARD -i \"$WAN\" -o %i -m state --state RELATED,ESTABLISHED -j ACCEPT; fi"
    )


def nat_postdown(subnet: str, iface_var: str = detect_wan_iface_script()) -> str:
    return (
        "iptables -t mangle -D FORWARD -i %i -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null || true; "
        "iptables -t mangle -D FORWARD -o %i -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null || true; "
        f"WAN={iface_var}; "
        f"[ -n \"$WAN\" ] && iptables -t nat -D POSTROUTING -s {subnet} -o \"$WAN\" -j MASQUERADE 2>/dev/null || true; "
        f"iptables -D FORWARD -i %i -j ACCEPT 2>/dev/null || true; "
        f"iptables -D FORWARD -o %i -j ACCEPT 2>/dev/null || true; "
        f"[ -n \"$WAN\" ] && iptables -D FORWARD -i \"$WAN\" -o %i -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || true"
    )


def _detect_compose_runtime(runner: RemoteRunner) -> str:
    """Return podman-compose, podman compose, or docker compose — whichever is available."""
    code, out, _ = runner.run("(docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && echo ok) || true", timeout=30, silent=True)
    if "ok" in out:
        return "docker compose"
    code, _, _ = runner.run("podman compose version >/dev/null 2>&1", timeout=30, silent=True)
    if code == 0:
        return "podman compose"
    code, _, _ = runner.run("command -v podman-compose >/dev/null 2>&1", timeout=30, silent=True)
    if code == 0:
        return "podman-compose"
    code, _, _ = runner.run("docker compose version >/dev/null 2>&1", timeout=30, silent=True)
    if code == 0:
        return "docker compose"
    raise RuntimeError("Podman/Docker Compose unavailable on VPS")


def podman_compose_up(
    runner: RemoteRunner,
    workdir: str,
    project_name: str,
    runtime: str | None = None,
) -> str:
    ensure_podman(runner)
    workdir_q = shell_path(workdir)
    code, _, _ = runner.run(f"test -d {workdir_q}")
    if code != 0:
        mkdir_remote(runner, workdir)
    project_q = shlex.quote(project_name)
    effective_runtime = runtime if isinstance(runtime, str) and runtime.strip() else _detect_compose_runtime(runner)
    publish_current(f"Deploying compose stack ({effective_runtime})", stage="compose")
    if effective_runtime == "podman compose":
        cmd = f"cd {workdir_q} && podman compose -p {project_q} up -d --remove-orphans"
    elif effective_runtime == "podman-compose":
        cmd = f"cd {workdir_q} && podman-compose -f docker-compose.yml -p {project_q} up -d"
    else:
        cmd = f"cd {workdir_q} && docker compose -p {project_q} up -d --remove-orphans"
    code, out, err = runner.run(cmd, timeout=900)
    if code != 0:
        detail = (err or out or "unknown error").strip()
        publish_current(f"Compose failed: {detail[:200]}", stage="compose", level="error")
        raise RuntimeError(f"compose up failed ({effective_runtime}): {detail}")
    publish_current(f"Compose stack deployed ({effective_runtime})", stage="compose")
    return effective_runtime


def podman_compose_down(
    runner: RemoteRunner,
    workdir: str,
    project_name: str,
    *,
    timeout: int = 120,
    strict: bool = False,
    runtime: str | None = None,
) -> None:
    publish_current(f"Stopping compose stack in {workdir}", stage="compose")
    workdir_q = shell_path(workdir)
    project_q = shlex.quote(project_name)
    if strict:
        code_d, _, _ = runner.run(f"test -d {workdir_q}", silent=True)
        if code_d != 0:
            return
        effective_runtime = runtime if isinstance(runtime, str) and runtime.strip() else _detect_compose_runtime(runner)
        if effective_runtime == "podman compose":
            cmd = f"cd {workdir_q} && podman compose -p {project_q} down"
        elif effective_runtime == "podman-compose":
            cmd = f"cd {workdir_q} && podman-compose -f docker-compose.yml -p {project_q} down"
        elif effective_runtime == "docker compose":
            cmd = f"cd {workdir_q} && docker compose -p {project_q} down"
        elif "podman" in str(effective_runtime).lower():
            cmd = f"cd {workdir_q} && (podman compose -p {project_q} down 2>/dev/null || podman-compose -f docker-compose.yml -p {project_q} down)"
        else:
            cmd = f"cd {workdir_q} && docker compose -p {project_q} down"
        code, out, err = runner.run(cmd, timeout=timeout)
        if code != 0:
            detail = (err or out or "unknown error").strip()
            publish_current(f"Compose down failed: {detail[:200]}", stage="compose", level="error")
            raise RuntimeError(f"compose down failed ({effective_runtime}): {detail}")
        return

    cmd = (
        f"cd {workdir_q} && "
        f"(podman-compose -f docker-compose.yml -p {project_q} down 2>/dev/null || "
        f"podman compose -p {project_q} down 2>/dev/null || "
        f"docker compose -p {project_q} down 2>/dev/null || true)"
    )
    runner.run(cmd, timeout=timeout)



def wait_for_remote_file(runner: RemoteRunner, path: str, attempts: int = 36, delay_sec: int = 5) -> bool:
    path_q = shlex.quote(path)
    for _ in range(attempts):
        code, out, _ = runner.run(f"test -f {path_q} && echo yes", silent=True)
        if code == 0 and "yes" in out:
            return True
        time.sleep(delay_sec)
    return False
