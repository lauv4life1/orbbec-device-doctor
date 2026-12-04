# -*- coding: utf-8 -*-
"""paramiko-compatible shim backed by the Android Java SSH bridge (JSch)."""
import base64
import io
import json


def _dec(raw):
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


class JavaSSH:
    _cls = None

    def __init__(self, host, user, password, port=22):
        self.host = host
        self.user = user
        self.password = password or ""
        self.port = int(port or 22)

    @classmethod
    def _bridge(cls):
        if cls._cls is None:
            from java import jclass
            cls._cls = jclass("com.orbbeccap.doctor.SshBridge")
        return cls._cls

    @classmethod
    def connect(cls, host, user, password, port=22, on_log=None):
        if on_log:
            on_log("使用内置 SSH 连接 %s ..." % host)
        self = cls(host, user, password, port)
        _, out, err = self.exec_command("echo __DOCTOR_OK__", timeout=20)
        if "__DOCTOR_OK__" not in out.read():
            msg = err.read().strip() or "SSH 认证失败或设备不可达"
            raise RuntimeError(msg[:300])
        return self

    def exec_command(self, cmd, timeout=30):
        raw = str(self._bridge().exec(
            self.host, self.user, self.password, self.port, cmd, int(timeout)))
        data = json.loads(raw)
        if data.get("error"):
            raise RuntimeError(data["error"])
        out = base64.b64decode(data.get("out") or "")
        err = base64.b64decode(data.get("err") or "")
        return None, io.StringIO(_dec(out)), io.StringIO(_dec(err).strip())

    def close(self):
        pass
