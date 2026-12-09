# -*- coding: utf-8 -*-
"""Shared Paramiko SSH / SFTP helpers reused across binocular, six-eye, YOLO, and inventory flows."""
import base64
import hashlib
import os
import posixpath
import shlex
import socket

DEFAULT_PASSWORD = os.environ.get("ORBBECCAP_DEVICE_PASSWORD", "cyber2077")
FACTORY_PASSWORD = "temppwd"
DEFAULT_USERS = ("root", "cat", "orbbec")


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def new_ssh_client():
    import paramiko

    client = paramiko.SSHClient()
    client._system_host_keys = paramiko.HostKeys()
    client._host_keys = paramiko.HostKeys()
    client._host_keys_filename = None
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    return client


def connect_one(host, username, password, port=22, sock=None, timeout=5):
    client = new_ssh_client()
    try:
        client.connect(
            hostname=host,
            port=int(port or 22),
            username=username,
            password=password,
            sock=sock,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            look_for_keys=False,
            allow_agent=False,
        )
        return client
    except Exception:
        try:
            client.close()
        except Exception:
            pass
        raise


def decode_text(raw):
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def open_ssh(host, password=None, port=22, users=DEFAULT_USERS, allow_factory=False, sock=None, timeout=5):
    """Try candidate SSH users (and optional factory password) until one authenticates.

    Returns (client, username, used_password).
    """
    import paramiko

    pw = (password or "").strip() or DEFAULT_PASSWORD
    pw_list = [pw]
    if allow_factory and pw == DEFAULT_PASSWORD and FACTORY_PASSWORD not in pw_list:
        pw_list.append(FACTORY_PASSWORD)

    last_exc = None
    # Try primary password across all candidate users before falling back to factory password.
    for secret in pw_list:
        for user in users:
            try:
                client = connect_one(host, user, secret, port=port, sock=sock, timeout=timeout)
                return client, user, secret
            except paramiko.AuthenticationException as exc:
                last_exc = exc
                continue
            except (TimeoutError, socket.timeout, ConnectionRefusedError, OSError):
                raise
            except Exception as exc:
                last_exc = exc
                # A direct-tcpip tunnel failure or transport error won't be fixed by another user.
                if sock is not None:
                    raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("SSH 认证失败，无法连接 %s" % host)


def exec_cmd(client, command, timeout=20):
    """Execute command and return (exit_code, stdout_str, stderr_str)."""
    _, out, err = client.exec_command(command, timeout=timeout)
    stdout = out.read().decode("utf-8", "replace")
    stderr = err.read().decode("utf-8", "replace")
    rc = out.channel.recv_exit_status()
    return rc, stdout, stderr


def sudo_script_cmd(script_body, username, password):
    """Build a POSIX shell command running script_body as root (via sudo if non-root).

    Uses base64 to avoid nested quoting issues across shells.
    """
    encoded_script = base64.b64encode(script_body.encode("utf-8")).decode("ascii")
    if username == "root":
        return "printf '%s' " + shlex.quote(encoded_script) + " | base64 -d | bash"
    encoded_pw = base64.b64encode(((password or "") + "\n").encode("utf-8")).decode("ascii")
    return (
        "__sc=$(mktemp /tmp/.doctor-cmd.XXXXXX); "
        "trap 'rm -f \"$__sc\"' EXIT HUP INT TERM; "
        "printf '%s' " + shlex.quote(encoded_script) + " | base64 -d > \"$__sc\"; "
        "if [ \"$(id -u)\" -eq 0 ]; then bash \"$__sc\"; "
        "elif sudo -n true 2>/dev/null; then sudo bash \"$__sc\"; "
        "else printf '%s' " + shlex.quote(encoded_pw) + " | base64 -d | sudo -S -p '' bash \"$__sc\"; fi"
    )


def exec_stream(client, command, on_line=None, timeout=600):
    """Execute a long-running command, streaming stdout/stderr lines to on_line."""
    chan = client.get_transport().open_session()
    chan.settimeout(timeout)
    chan.set_combine_stderr(True)
    chan.exec_command(command)
    buf = ""
    lines = []
    while True:
        chunk = chan.recv(4096)
        if not chunk:
            break
        buf += chunk.decode("utf-8", "replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            line = line.rstrip("\r")
            lines.append(line)
            if on_line:
                on_line(line)
    if buf:
        line = buf.rstrip("\r")
        lines.append(line)
        if on_line:
            on_line(line)
    rc = chan.recv_exit_status()
    chan.close()
    return rc, lines


def sftp_upload(client, local_path, remote_path, on_progress=None):
    """Upload a local file over Paramiko SFTP with optional (sent, total) callback."""
    total = os.path.getsize(local_path)
    sftp = client.open_sftp()
    try:
        parent = posixpath.dirname(remote_path)
        if parent and parent != "/":
            exec_cmd(client, "mkdir -p " + shlex.quote(parent), timeout=10)
        last_pct = -1

        def _cb(sent, tot):
            nonlocal last_pct
            if not on_progress or not tot:
                return
            pct = int(sent * 100 / tot)
            if pct >= last_pct + 5 or sent == tot:
                last_pct = pct
                on_progress(sent, tot, pct)

        sftp.put(local_path, remote_path, callback=_cb, confirm=True)
    finally:
        try:
            sftp.close()
        except Exception:
            pass
    return total
