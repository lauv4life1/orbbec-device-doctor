#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OrbbecCap 设备医生 · 手机版后台

在手机（Termux）本机起一个只监听 127.0.0.1 的小服务：
  · 浏览器打开 http://127.0.0.1:8765 即可使用
  · SSH 优先用 paramiko；手机上没有 paramiko 时自动用系统 ssh + sshpass
  · 采集全部只读；修复动作必须前端二次确认，且服务端再次校验 confirm
"""
import argparse
import hmac
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "lib"))
import doctor_core as core  # noqa: E402
import upgrade as upgrade_engine  # noqa: E402

WEB_DIR = os.path.join(HERE, "web")
DEFAULT_PASSWORD = os.environ.get("ORBBECCAP_DEVICE_PASSWORD", "cyber2077")
AUDIT_DIR = os.path.join(os.path.expanduser("~"), ".orbbeccap-doctor")
AUDIT_LOG = os.path.join(AUDIT_DIR, "audit.log")

LOGIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>设备医生 · 访问码</title><style>
body{background:#070c16;color:#e6edf7;font:16px/1.6 -apple-system,"PingFang SC",sans-serif;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
.box{width:86%;max-width:360px}h1{font-size:20px;margin:0 0 6px}
p{color:#8ea1bd;font-size:13px;margin:0 0 14px}
input{width:100%;box-sizing:border-box;font-size:22px;letter-spacing:6px;padding:12px;
border-radius:10px;border:1px solid #24344f;background:#0d1626;color:#fff;text-align:center}
button{margin-top:12px;width:100%;padding:12px;font-size:16px;border:0;border-radius:10px;
background:#22a7f0;color:#04121f;font-weight:700}
</style></head><body><div class="box"><h1>设备医生</h1>
<p>请输入安卓机上显示的 6 位访问码</p>
<form method="get" action="/"><input name="k" inputmode="numeric" maxlength="6"
autocomplete="one-time-code" autofocus placeholder="访问码"><button>进入</button></form>
</div></body></html>"""

REPAIR_WHITELIST = {
    "mute_off", "play_cmd_reset", "sd_mount", "restart_capd",
    "stop_observiced", "time_sync", "clean_logs", "reboot",
}
EXTRA_ACTIONS = {"restart_capd", "reboot", "time_sync", "clean_logs"}

LOCK = threading.RLock()
STATE = {"client": None, "diag": None, "host": "", "user": "root", "port": 22,
         "repair_results": None}
JOB = {"id": 0, "kind": "", "state": "idle", "log": [], "error": "",
       "result": None, "started": 0.0}
LAN = {"enabled": False, "pin": "", "server": None, "port": 8766}


def log_line(msg):
    with LOCK:
        JOB["log"].append("%s  %s" % (datetime.now().strftime("%H:%M:%S"), msg))


def close_client():
    c = STATE.get("client")
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
    STATE["client"] = None


def decode_bytes(raw):
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


class LocalSSH:
    """用系统 ssh 实现 paramiko 的最小接口（exec_command/close）。"""

    def __init__(self, host, user, password, port=22):
        self.host, self.user, self.port = host, user, port
        self.password = password or ""
        self.ssh = shutil.which("ssh")
        self.sshpass = shutil.which("sshpass")
        if not self.ssh:
            raise RuntimeError("系统里没有 ssh，请先安装 openssh")
        if self.password and not self.sshpass:
            raise RuntimeError("密码登录需要 sshpass：pkg install sshpass")

    def _base(self):
        sock = os.path.join(tempfile.gettempdir(), "orbdoctor-%h_%p")
        return [self.ssh, "-p", str(self.port),
                "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR",
                "-o", "ConnectTimeout=15",
                "-o", "ServerAliveInterval=10",
                "-o", "ControlMaster=auto",
                "-o", "ControlPath=" + sock,
                "-o", "ControlPersist=180",
                "-o", "PreferredAuthentications=password,keyboard-interactive",
                self.user + "@" + self.host]

    def exec_command(self, cmd, timeout=30):
        args = self._base() + [cmd]
        env = dict(os.environ)
        if self.password:
            args = [self.sshpass, "-e"] + args
            env["SSHPASS"] = self.password
        try:
            p = subprocess.run(args, capture_output=True, env=env,
                               timeout=max(20, timeout + 5))
        except subprocess.TimeoutExpired:
            raise TimeoutError("SSH 命令超时（%ss）" % timeout)
        return None, io.StringIO(decode_bytes(p.stdout)), io.StringIO(decode_bytes(p.stderr))

    def close(self):
        pass


def connect_device(host, user, password, port=22, on_log=None):
    if core.paramiko is not None:
        c = core.connect(host, user, password, port=port, tries=2, on_log=on_log)
        return c
    if on_log:
        on_log("使用系统 ssh 连接 %s ..." % host)
    c = LocalSSH(host, user, password, port)
    _, out, err = c.exec_command("echo __DOCTOR_OK__", timeout=20)
    if "__DOCTOR_OK__" not in out.read():
        msg = err.read().strip() or "SSH 认证失败或设备不可达"
        raise RuntimeError(msg[:300])
    return c


def friendly_error(exc):
    import socket as _socket
    if core.paramiko is not None and isinstance(exc, core.paramiko.AuthenticationException):
        return "SSH 密码错误，请确认设备密码"
    if isinstance(exc, (_socket.timeout, TimeoutError)):
        return "连接超时：设备不可达或 IP 不对"
    if isinstance(exc, ConnectionRefusedError):
        return "设备拒绝连接：SSH 端口未开启或被防火墙拦截"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (101, 113):
        return "网络不可达：确认手机与设备在同一网络"
    if isinstance(exc, RuntimeError) and str(exc):
        return str(exc)
    return "%s: %s" % (type(exc).__name__, exc)


def start_job(kind, fn):
    with LOCK:
        if JOB["state"] == "running" or upgrade_engine.state_snapshot()["state"] == "running":
            return None
        JOB.update({"id": JOB["id"] + 1, "kind": kind, "state": "running",
                    "log": [], "error": "", "result": None, "started": time.time()})

    def runner():
        try:
            res = fn()
            with LOCK:
                JOB["result"] = res
                JOB["state"] = "done"
        except Exception as exc:
            with LOCK:
                JOB["state"] = "error"
                JOB["error"] = friendly_error(exc)
                JOB["log"].append("失败：" + JOB["error"])

    threading.Thread(target=runner, daemon=True).start()
    return JOB["id"]


def job_connect(host, user, password, port):
    log_line("连接 %s ..." % host)
    close_client()
    c = connect_device(host, user, password, port, on_log=log_line)
    try:
        # collect() 需要凭据经头戴通道只读读取左右腕的 PPS 明细
        c._doctor_host, c._doctor_user, c._doctor_password = host, user, password
        c._doctor_port = port
    except Exception:
        pass
    try:
        D, sec = core.collect(c, on_log=log_line)
        diag = core.diagnose(host, D, sec)
    except Exception:
        try:
            c.close()
        except Exception:
            pass
        raise
    with LOCK:
        STATE.update({"client": c, "diag": diag, "host": host, "user": user, "port": port,
                      "repair_results": None})
        JOB["result"] = {"diag": diag.as_dict()}
    log_line("体检完成：健康分 %d，问题 %d 项" % (diag.overall, len(diag.findings)))
    return JOB["result"]


def job_repair(actions):
    with LOCK:
        client, diag = STATE["client"], STATE["diag"]
    if client is None or diag is None:
        raise RuntimeError("还没有体检结果，请先连接设备")
    engine = core.RepairEngine(client, diag)
    results = []
    for key in actions:
        if key not in REPAIR_WHITELIST:
            results.append({"key": key, "ok": False, "msg": "不在修复白名单"})
            continue
        fx = engine.available(key)
        if fx is None and key not in EXTRA_ACTIONS:
            results.append({"key": key, "ok": False, "msg": "当前问题清单里没有该修复项"})
            continue
        log_line("执行修复：%s ..." % key)
        ok, msg = engine.run(key)
        log_line("  %s：%s" % ("成功" if ok else "失败", msg))
        results.append({"key": key, "ok": ok, "msg": msg})
    log_line("重新体检 ...")
    D, sec = core.collect(client, on_log=lambda m: None)
    new_diag = core.diagnose(STATE["host"], D, sec)
    with LOCK:
        STATE["diag"] = new_diag
        STATE["repair_results"] = results
        JOB["result"] = {"diag": new_diag.as_dict(), "repairs": results}
    write_audit(results)
    return JOB["result"]


def write_audit(results):
    try:
        os.makedirs(AUDIT_DIR, exist_ok=True)
        with open(AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "host": STATE.get("host"), "user": STATE.get("user"),
                "results": results,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass


CANDIDATE_IPS = ["192.168.50.1", "192.168.60.1"]
CANDIDATE_NETS = ["192.168.50.0/24", "192.168.60.0/24",
                  "192.168.43.0/24", "192.168.100.0/24",
                  "192.168.232.0/24", "172.20.10.0/24"]


INV_SCRIPT = r"""
echo __INV_BEGIN__
for f in /etc/cyber-cap/device_id.json /customer/cyber-cap/device_id.json /etc/cyber-wrist/device_id.json /customer/cyber-wrist/device_id.json; do
  if [ -f "$f" ]; then
    echo "idfile=$f"
    head -c 65536 "$f" 2>/dev/null
    echo
    echo __INV_ID_END__
    break
  fi
done
echo __INV_SERIAL__
head -c 129 /product/serial_number 2>/dev/null
echo
sed -n 's/^Serial[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo 2>/dev/null | head -1
echo __INV_COMPAT__
tr '\000' ' ' < /proc/device-tree/compatible 2>/dev/null
echo
echo __INV_ROLE__
awk 'BEGIN{s=0} /^[[:space:]]*\[/{s=($0 ~ /^[[:space:]]*\[device\][[:space:]]*$/);next} s && /^[[:space:]]*type[[:space:]]*=/{sub(/^[^=]*=/,"");gsub(/[[:space:]]/,"");print}' /product/factory/deviceinfo.ini 2>/dev/null
echo __INV_VER__
readlink /customer/orbbeccap/current 2>/dev/null
grep -m1 '"version"' /customer/orbbeccap/current/manifest.json 2>/dev/null
cat /root/cyberwrist/VERSION 2>/dev/null
cat /var/lib/cyber-cap/ota/installed_version 2>/dev/null
cat /var/lib/cyber-cap/installed_version 2>/dev/null
echo __INV_END__
"""

NAME_RE = re.compile(r"^(CC|OC|CWL|CWR|OWL|OWR)([0-9]{1,6})$")
UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
ZERO_UUID = "00000000-0000-0000-0000-000000000000"


def _inv_section(text, name):
    m = re.search(r"__INV_%s__\r?\n(.*?)(?=(?:\r?\n)?__INV_|$)" % name, text, re.S)
    return m.group(1).strip() if m else ""


def _norm_serial(s):
    s = (s or "").strip().lower()
    return (s.lstrip("0") or "0") if re.fullmatch(r"[0-9a-f]+", s) else s


def parse_inventory(host, text, via="直连"):
    m = re.search(r"idfile=([^\r\n]*)\r?\n(.*?)__INV_ID_END__", text, re.S)
    idfile, idraw = (m.group(1).strip(), m.group(2)) if m else ("", "")

    serial_lines = _inv_section(text, "SERIAL").splitlines()
    board_serial = serial_lines[0].strip() if serial_lines else ""
    cpu_serial = serial_lines[1].strip() if len(serial_lines) > 1 else ""
    compat = _inv_section(text, "COMPAT").lower()
    role = _inv_section(text, "ROLE").strip()
    ver_lines = [x.strip() for x in _inv_section(text, "VER").splitlines() if x.strip()]

    ident = {}
    parse_err = ""
    if idraw:
        raw = idraw.strip()
        try:
            ident = json.loads(raw)
        except Exception:
            try:
                s, e = raw.find("{"), raw.rfind("}")
                ident = json.loads(raw[s:e + 1])
            except Exception:
                parse_err = "身份文件无法解析"
        if not isinstance(ident, dict):
            ident = {}
            parse_err = parse_err or "身份文件不是对象"

    name = str(ident.get("readable_name") or "").strip()
    suit = str(ident.get("suit_id") or "").strip()
    devid = str(ident.get("device_id") or "").strip()
    sid = str(ident.get("serial_id") or "").strip()

    version = ""
    for line in ver_lines:
        mv = re.search(r'"version"\s*:\s*"([^"]+)"', line)
        if mv:
            version = mv.group(1)
            break
    if not version:
        for line in ver_lines:
            base = line.rstrip("/").split("/")[-1]
            if re.fullmatch(r"\d+\.\d+(?:\.\d+)*", base):
                version = base
                break
    if not version and ver_lines:
        version = ver_lines[0][:40]

    if "cyber-wrist" in idfile or role in ("1", "2") or "rv1106" in compat:
        kind = "wrist"
    elif "cyber-cap" in idfile or role == "0" or "rk3576" in compat:
        kind = "head"
    else:
        kind = "unknown"
    if kind == "head" and ("/etc/cyber-cap/" in idfile or "rk3576" in compat) and role != "0":
        kind_name = "六目头戴"
    else:
        kind_name = {"head": "头戴", "wrist": "腕部", "unknown": "未知"}.get(kind)

    issues = []

    def iss(level, msg):
        issues.append({"level": level, "text": msg})

    if not idfile:
        iss("error", "身份文件缺失，按缺省身份运行（平台会报验证异常）")
    if parse_err:
        iss("error", parse_err)
    if idfile and not parse_err:
        if not name:
            iss("error", "未登记身份（仅硬件识别）")
        elif not NAME_RE.match(name):
            iss("error", "身份编号格式不正确：%s" % name)
        elif name in ("OC000", "CC000"):
            iss("error", "未配号（%s）" % name)
        if not suit or suit.lower() == ZERO_UUID:
            iss("error", "suit_id 未配号或为全零")
        elif not UUID_RE.match(suit):
            iss("error", "suit_id 不是合法 UUID：%s" % suit)
        if not devid or devid.lower() == ZERO_UUID:
            iss("error", "device_id 未配号或为全零")
        elif not UUID_RE.match(devid):
            iss("error", "device_id 不是合法 UUID：%s" % devid)
        if not sid:
            iss("warn", "身份里没有 serial_id")
        if sid and not board_serial:
            iss("warn", "机身序列号未回读（/product/serial_number 为空）")
        elif sid and board_serial and _norm_serial(sid) != _norm_serial(board_serial):
            iss("error", "身份序列号与主板不一致（身份 %s / 主板 %s）" % (sid, board_serial))
        elif sid and board_serial and sid.lower() != board_serial.lower():
            iss("warn", "身份序列号缺前导0（身份 %s / 主板 %s）" % (sid, board_serial))
    if not board_serial:
        cand = cpu_serial or "未读到"
        iss("warn", "机身序列号未回读；CPU Serial：%s" % cand)
    if not version:
        iss("warn", "版本未读到（current 链接与 manifest 均为空）")
    if kind == "unknown":
        iss("warn", "设备角色未知（deviceinfo.ini 缺失或 type 为空）")

    ok = not any(x["level"] == "error" for x in issues)
    return {
        "host": host, "via": via, "kind": kind, "kind_name": kind_name,
        "name": name, "serial": board_serial or cpu_serial,
        "serial_id": sid, "suit_id": suit, "device_id": devid,
        "version": version, "idfile": idfile,
        "issues": issues, "ok": ok,
        "checked": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _probe_via_client(client, host, via="直连"):
    out, _err = core.exec_read(client, INV_SCRIPT, timeout=25)
    return parse_inventory(host, out, via=via)


def inventory_probe_group(host, password, port=22):
    """Probe a target host (and any wrists behind its AP via direct-tcpip); returns (items, errors)."""
    from ssh_common import open_ssh
    import device_versions as dv

    pw = (password or "").strip() or DEFAULT_PASSWORD
    client = None
    last = None
    try:
        try:
            client, _user, used_pw = open_ssh(
                host, password=pw, port=port, users=("root", "cat", "orbbec"), allow_factory=True, timeout=6
            )
            head_item = _probe_via_client(client, host, via="直连")
        except Exception as exc:
            # Fallback to connect_device (JavaSSH) if Paramiko transport failed in restricted env
            try:
                for user in ("root", "cat", "orbbec"):
                    try:
                        c = connect_device(host, user, pw, port, on_log=log_line)
                        try:
                            return [_probe_via_client(c, host, via="直连")], []
                        finally:
                            c.close()
                    except Exception as e2:
                        last = e2
                raise last or exc
            except Exception as final_exc:
                raise final_exc from exc

        items = [head_item]
        errors = []
        if head_item["kind"] == "head":
            try:
                ap_out, _ = core.exec_read(client, dv.AP_CMD, timeout=8)
            except Exception:
                ap_out = ""
            try:
                ap_candidates = dv._candidates(ap_out) or []
            except Exception:
                ap_candidates = []
            transport = client.get_transport() if hasattr(client, "get_transport") else None
            if transport and ap_candidates:
                via_label = "经头戴 " + (head_item.get("name") or host)
                for wip in ap_candidates:
                    w_client = None
                    try:
                        with transport.open_channel("direct-tcpip", (wip, 22), ("127.0.0.1", 0), timeout=4) as ch:
                            w_client, _, _ = open_ssh(
                                wip, password=used_pw, port=22, users=("root", "cat", "orbbec"),
                                allow_factory=True, sock=ch, timeout=5
                            )
                            items.append(_probe_via_client(w_client, wip, via=via_label))
                    except Exception as wexc:
                        errors.append({"host": "%s (%s)" % (wip, via_label), "error": friendly_error(wexc)})
                    finally:
                        if w_client is not None:
                            try:
                                w_client.close()
                            except Exception:
                                pass
        return items, errors
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def inventory_probe(host, password, port=22):
    items, _errors = inventory_probe_group(host, password, port=port)
    return items[0]


INV_STATE = {"items": [], "errors": [], "mode": "", "checked": ""}


def job_inventory(mode, ip, password):
    if mode == "scan":
        log_line("扫描本机网段并读取设备身份 ...")
        scan = scan_network()
        hosts = [f["ip"] for f in scan.get("found", [])][:24]
        log_line("发现 SSH 端口 %d 个，开始核验 ..." % len(hosts))
        if not hosts:
            with LOCK:
                INV_STATE.update({"items": [], "errors": [], "mode": "scan",
                                  "checked": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
                JOB["result"] = {"inventory": dict(INV_STATE)}
            return JOB["result"]
    else:
        hosts = [ip]
        log_line("核验 %s 的身份 ..." % ip)
    items, errors = [], []
    seen_keys = set()
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(inventory_probe_group, h, password): h for h in hosts}
        for fut in as_completed(futs):
            host = futs[fut]
            try:
                grp_items, grp_errs = fut.result()
                for item in grp_items:
                    dedup_key = (item.get("host"), item.get("via"), item.get("serial"))
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    items.append(item)
                    log_line("%s（%s）：%s %s（%s）" % (
                        item["host"], item["via"], item["kind_name"],
                        item["name"] or "未配号", "通过" if item["ok"] else "未通过"))
                errors.extend(grp_errs)
            except Exception as exc:
                msg = friendly_error(exc)
                errors.append({"host": host, "error": msg})
                log_line("%s：%s" % (host, msg))
    items.sort(key=lambda x: x["host"])
    with LOCK:
        INV_STATE.update({"items": items, "errors": errors, "mode": mode,
                          "checked": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        JOB["result"] = {"inventory": dict(INV_STATE)}
    return JOB["result"]


def render_inventory_html(data):
    items = data.get("items") or []
    errors = data.get("errors") or []
    bad = sum(1 for x in items if not x.get("ok"))
    cards = []
    for it in items:
        issues = "".join(
            '<li class="%s">%s</li>' % (html_escape(i["level"]), html_escape(i["text"]))
            for i in it.get("issues") or []) or '<li class="info">未发现问题</li>'
        cards.append(
            '<div class="card %s"><div class="head"><b>%s · %s</b>'
            '<span class="badge %s">%s</span></div>'
            '<table>'
            '<tr><td>IP</td><td>%s</td><td>路径</td><td>%s</td></tr>'
            '<tr><td>编号</td><td>%s</td><td>版本</td><td>%s</td></tr>'
            '<tr><td>机身序列号</td><td>%s</td><td>身份序列号</td><td>%s</td></tr>'
            '<tr><td>suit_id</td><td colspan="3">%s</td></tr>'
            '<tr><td>device_id</td><td colspan="3">%s</td></tr>'
            '<tr><td>身份文件</td><td colspan="3">%s</td></tr>'
            '</table><ul class="issues">%s</ul></div>' % (
                "ok" if it.get("ok") else "bad",
                html_escape(it.get("kind_name") or "设备"),
                html_escape(it.get("name") or "未配号"),
                "ok" if it.get("ok") else "bad",
                "身份通过" if it.get("ok") else "身份未通过",
                html_escape(it.get("host") or ""), html_escape(it.get("via") or "直连"),
                html_escape(it.get("name") or "空"), html_escape(it.get("version") or "未读到"),
                html_escape(it.get("serial") or "未读到"), html_escape(it.get("serial_id") or "空"),
                html_escape(it.get("suit_id") or "空"), html_escape(it.get("device_id") or "空"),
                html_escape(it.get("idfile") or "缺失"), issues))
    err_html = "".join('<li class="error">%s：%s</li>' % (
        html_escape(e["host"]), html_escape(e["error"])) for e in errors)
    return """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OrbbecCap 设备身份核验报告</title><style>
body{margin:0;background:#070c16;color:#e6edf7;font:14px/1.6 -apple-system,"PingFang SC",sans-serif}
.wrap{max-width:860px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:6px 0 2px}.meta{color:#8fa3c0;font-size:12px}
.sum{background:#0d1626;border:1px solid #1e2b44;border-radius:14px;padding:14px 16px;margin:16px 0}
.card{background:#0d1626;border:1px solid #1e2b44;border-radius:14px;padding:14px 16px;margin:14px 0}
.card.ok{border-color:#14532d}.card.bad{border-color:#7f1d1d}
.head{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.badge{font-size:12px;padding:3px 10px;border-radius:999px}
.badge.ok{background:#052e16;color:#4ade80}.badge.bad{background:#450a0a;color:#f87171}
table{width:100%%;border-collapse:collapse;font-size:12px}td{padding:4px 6px;border-bottom:1px solid #16233a;color:#cbd5e1;word-break:break-all}
td:nth-child(odd){color:#8fa3c0;width:90px}ul.issues{margin:8px 0 0;padding-left:18px;font-size:12px}
li.error{color:#f87171}li.warn{color:#fbbf24}li.info{color:#60a5fa}
.foot{margin-top:22px;color:#6b7f9e;font-size:11px;border-top:1px solid #16233a;padding-top:12px}
</style></head><body><div class="wrap">
<h1>设备身份核验报告</h1>
<div class="meta">核验时间 %s · 方式 %s · 设备 %d 台 · 未通过 %d 台</div>
<div class="sum">手机热点/设备 AP 直连，只读读取身份文件、序列号与版本；未修改设备。</div>
%s
%s
<div class="foot">OrbbecCap 设备医生 · 手机版 · 本报告可直接转发给研发或售后。</div>
</div></body></html>""" % (
        html_escape(data.get("checked") or ""),
        "扫描本机网段" if data.get("mode") == "scan" else "指定 IP",
        len(items), bad, "".join(cards), err_html)


def html_escape(s):
    import html as _html
    return _html.escape(str(s or ""))


def _quick_identity_enrich(found, password):
    """Best-effort fast read of device number/role/version on discovered SSH IPs; never drops or blocks hosts."""
    if not found:
        return found
    from concurrent.futures import ThreadPoolExecutor
    import device_versions as dv
    from ssh_common import open_ssh

    pw = (password or "").strip() or DEFAULT_PASSWORD

    def _probe(entry):
        ip = entry["ip"]
        out = dict(entry, name="", role="", family="", version="", serial="")
        client = None
        try:
            client, _, _ = open_ssh(ip, password=pw, users=("root", "cat"), allow_factory=True, timeout=2.5)
            ident = dv._identity(ip, dv._read(client, dv.VERSION_CMD))
            out.update({
                "name": ident.get("name") or "",
                "role": ident.get("role") or "",
                "family": ident.get("family") or "",
                "version": ident.get("version") or "",
                "serial": ident.get("serial") or "",
            })
        except Exception:
            pass
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        return out

    head = found[:12]
    tail = found[12:]
    with ThreadPoolExecutor(max_workers=min(6, len(head))) as ex:
        enriched = list(ex.map(_probe, head))
    return enriched + [dict(e, name="", role="", family="", version="", serial="") for e in tail]


def scan_network(password=None, enrich=False):
    details = core.local_ipv4_details()
    local = sorted(ip for _, ip, _ in details)
    targets = set(CANDIDATE_IPS)
    nets = []
    for name, ip, _plen in details:
        if core.is_cellular_if(name):
            continue
        nets.append(ip.rsplit(".", 1)[0] + ".0/24")
    nets = list(dict.fromkeys(nets))[:4]
    if not nets:
        nets = CANDIDATE_NETS[:4]
    for net in nets:
        try:
            import ipaddress
            targets.update(str(h) for h in ipaddress.ip_network(net, strict=False).hosts())
        except Exception:
            continue
    if len(targets) > 1200:
        targets = set(CANDIDATE_IPS)
    found = []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=128) as ex:
        pairs = list(ex.map(lambda ip: (ip, core.probe_ssh(ip, timeout=0.6)), sorted(targets)))
    for ip, banner in pairs:
        if banner and banner.startswith(b"SSH-2.0"):
            text = banner.split(b"\r\n", 1)[0].split(b"\n", 1)[0]
            found.append({"ip": ip, "banner": text.decode("ascii", "replace").strip()[:80]})
    if enrich and found:
        found = _quick_identity_enrich(found, password)
    return {"local": local, "nets": nets, "found": found}


class Handler(BaseHTTPRequestHandler):
    server_version = "OrbbecDoctorMobile/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return {}

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            key, _, val = part.strip().partition("=")
            if key == name:
                return val
        return ""

    def _lan_gate(self):
        token = getattr(self.server, "lan_token", None)
        if not token:
            return True
        want = (parse_qs(urlparse(self.path).query).get("k") or [""])[0]
        if want and hmac.compare_digest(want, token):
            self._send(302, b"", "text/plain; charset=utf-8", extra={
                "Location": "/",
                "Set-Cookie": "doctor_key=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=86400" % token,
            })
            return False
        if hmac.compare_digest(self._cookie("doctor_key"), token):
            return True
        if urlparse(self.path).path.startswith("/api/"):
            self._json({"error": "需要访问码：请在安卓机“设备医生”里查看局域网共享地址"}, 401)
        else:
            self._send(401, LOGIN_HTML, "text/html; charset=utf-8")
        return False

    def do_GET(self):
        if not self._lan_gate():
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/web/"):
            return self._static(path[5:])
        if path == "/api/ping":
            return self._json({"app": "orbbeccap-doctor"})
        if path == "/api/lan":
            return self._json(lan_state())
        if path == "/api/state":
            with LOCK:
                diag = STATE["diag"]
                return self._json({
                    "connected": diag is not None,
                    "host": STATE["host"],
                    "diag": diag.as_dict() if diag else None,
                    "repair_results": STATE["repair_results"],
                })
        if path == "/api/job":
            with LOCK:
                return self._json({k: JOB[k] for k in ("id", "kind", "state", "log", "error")})
        if path == "/api/report":
            return self._report()
        if path == "/api/inventory/state":
            with LOCK:
                return self._json(dict(INV_STATE))
        if path == "/api/inventory/report":
            return self._inv_report()
        if path == "/api/audit":
            try:
                with open(AUDIT_LOG, encoding="utf-8") as fh:
                    lines = fh.readlines()[-50:]
            except Exception:
                lines = []
            return self._json({"lines": [x.rstrip() for x in lines]})
        if path == "/api/upgrade/state":
            return self._json(upgrade_engine.state_snapshot())
        if path == "/api/upgrade/bundled":
            return self._json(upgrade_engine.bundled_info())
        rel = path.lstrip("/")
        if rel and os.path.isfile(os.path.join(WEB_DIR, rel)):
            return self._static(rel)
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        if not self._lan_gate():
            return
        path = urlparse(self.path).path
        body = self._body()
        if path == "/api/lan":
            try:
                if body.get("enabled"):
                    err = lan_start()
                    if err:
                        return self._json({"error": "开启失败：%s" % err}, 500)
                else:
                    lan_stop()
            except Exception as exc:
                return self._json({"error": "%s: %s" % (type(exc).__name__, exc)}, 500)
            return self._json(lan_state())
        if path == "/api/scan":
            try:
                return self._json(scan_network(
                    password=body.get("password") or DEFAULT_PASSWORD,
                    enrich=bool(body.get("enrich", True)),
                ))
            except Exception as exc:
                return self._json({"error": "%s: %s" % (type(exc).__name__, exc)}, 500)
        if path == "/api/inventory":
            mode = body.get("mode") or "ip"
            host = (body.get("ip") or "").strip()
            if mode not in ("ip", "scan"):
                return self._json({"error": "未知方式"}, 400)
            if mode == "ip" and not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host):
                return self._json({"error": "请填写完整 IPv4，例如 192.168.50.1"}, 400)
            job = start_job("inventory", lambda: job_inventory(
                mode, host, body.get("password") or DEFAULT_PASSWORD))
            if job is None:
                return self._json({"error": "已有任务在运行，请稍等"}, 409)
            return self._json({"job": job})
        if path == "/api/connect":
            host = (body.get("ip") or "").strip()
            if not host:
                return self._json({"error": "请填写设备 IP"}, 400)
            job = start_job("connect", lambda: job_connect(
                host, body.get("user") or "root",
                body.get("password") or DEFAULT_PASSWORD, int(body.get("port") or 22)))
            if job is None:
                return self._json({"error": "已有任务在运行，请稍等"}, 409)
            return self._json({"job": job})
        if path == "/api/repair":
            if body.get("confirm") is not True:
                return self._json({"error": "修复必须二次确认"}, 400)
            actions = [a for a in (body.get("actions") or []) if isinstance(a, str)]
            if not actions:
                return self._json({"error": "没有选择修复项"}, 400)
            job = start_job("repair", lambda: job_repair(actions))
            if job is None:
                return self._json({"error": "已有任务在运行，请稍等"}, 409)
            return self._json({"job": job})
        if path == "/api/upgrade/prepare":
            try:
                upgrade_engine.configure(os.path.join(os.path.dirname(WEB_DIR), "upgrade"))
                pkg = upgrade_engine.prepare(
                    body.get("path") or "",
                    target_kind=body.get("target_kind") or "bino",
                )
            except Exception as exc:
                return self._json({"error": "%s: %s" % (type(exc).__name__, exc)}, 400)
            return self._json({"ok": True, "pkg": pkg})
        if path == "/api/upgrade/prepare_bundled":
            try:
                upgrade_engine.configure(os.path.join(os.path.dirname(WEB_DIR), "upgrade"))
                pkg = upgrade_engine.prepare_bundled(
                    target_kind=body.get("target_kind") or "bino",
                )
            except Exception as exc:
                return self._json({"error": "%s: %s" % (type(exc).__name__, exc)}, 400)
            return self._json({"ok": True, "pkg": pkg})
        if path == "/api/upgrade/precheck":
            try:
                upgrade_engine.configure(os.path.join(os.path.dirname(WEB_DIR), "upgrade"))
                info = upgrade_engine.precheck(
                    body.get("ip") or "",
                    body.get("password") or DEFAULT_PASSWORD,
                    int(body.get("port") or 22),
                    body.get("serial") or "",
                    target_kind=body.get("target_kind") or "bino",
                )
            except Exception as exc:
                return self._json({"error": friendly_error(exc)}, 502)
            return self._json(info)
        if path == "/api/upgrade/recheck":
            try:
                return self._json(upgrade_engine.recheck(
                    body.get("started"), body.get("password") or DEFAULT_PASSWORD))
            except Exception as exc:
                return self._json({"error": friendly_error(exc)}, 502)
        if path == "/api/upgrade/start":
            if body.get("confirm") is not True:
                return self._json({"error": "升级或安装必须二次确认"}, 400)
            try:
                upgrade_engine.configure(os.path.join(os.path.dirname(WEB_DIR), "upgrade"))
                with LOCK:
                    if JOB["state"] == "running":
                        return self._json({"error": "已有体检、核验或修复任务在运行，请稍等"}, 409)
                    info = upgrade_engine.start(
                        body.get("ip") or "",
                        body.get("password") or DEFAULT_PASSWORD,
                        body.get("serial") or "",
                        body.get("wrists"),
                        body.get("package_sha256"),
                        target_kind=body.get("target_kind") or "bino",
                    )
            except Exception as exc:
                return self._json({"error": friendly_error(exc)}, 400)
            return self._json(info)
        if path == "/api/disconnect":
            close_client()
            with LOCK:
                STATE["diag"] = None
                STATE["host"] = ""
                STATE["repair_results"] = None
            return self._json({"ok": True})
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def _static(self, rel):
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.realpath(WEB_DIR) + os.sep):
            return self._send(403, "forbidden", "text/plain; charset=utf-8")
        ctype = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png"}.get(os.path.splitext(full)[1],
                                                                   "application/octet-stream")
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except Exception:
            return self._send(404, "not found", "text/plain; charset=utf-8")
        return self._send(200, data, ctype)

    def _inv_report(self):
        with LOCK:
            data = dict(INV_STATE)
        if not data.get("items") and not data.get("errors"):
            return self._json({"error": "还没有核验结果"}, 400)
        html_doc = render_inventory_html(data)
        name = "身份核验_%s.html" % datetime.now().strftime("%Y%m%d-%H%M%S")
        return self._json({"filename": name, "html": html_doc})

    def _report(self):
        with LOCK:
            diag = STATE["diag"]
            results = STATE["repair_results"]
        if diag is None:
            return self._json({"error": "还没有体检结果"}, 400)
        html = core.render_html(diag, repair_results=results)
        name = "体检报告_%s_%s.html" % (diag.host.replace(":", "-"),
                                        datetime.now().strftime("%Y%m%d-%H%M%S"))
        return self._json({"filename": name, "html": html})


def lan_ipv4s():
    try:
        details = core.local_ipv4_details()
    except Exception:
        return []
    ips = []
    for name, ip, _plen in details:
        if core.is_cellular_if(name):
            continue
        if ip.startswith(("127.", "169.254.", "0.")):
            continue
        ips.append(ip)
    return sorted(dict.fromkeys(ips))


def lan_state():
    with LOCK:
        enabled = LAN["enabled"]
        pin = LAN["pin"]
    ips = lan_ipv4s() if enabled else []
    urls = ["http://%s:%d/?k=%s" % (ip, LAN["port"], pin) for ip in ips] if enabled else []
    return {"enabled": enabled, "pin": pin if enabled else "",
            "port": LAN["port"], "ips": ips, "urls": urls}


def lan_start():
    with LOCK:
        if LAN["server"] is not None:
            return ""
        pin = LAN["pin"] or ("%06d" % (int.from_bytes(os.urandom(4), "big") % 1000000))
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", LAN["port"]), Handler)
        except OSError as exc:
            return str(exc)
        srv.daemon_threads = True
        srv.lan_token = pin
        threading.Thread(target=srv.serve_forever, name="doctor-lan", daemon=True).start()
        LAN.update({"enabled": True, "pin": pin, "server": srv})
        return ""


def lan_stop():
    with LOCK:
        srv = LAN.get("server")
        LAN.update({"enabled": False, "pin": "", "server": None})
    if srv is not None:
        def _close():
            try:
                srv.shutdown()
            finally:
                try:
                    srv.server_close()
                except Exception:
                    pass
        threading.Thread(target=_close, name="doctor-lan-close", daemon=True).start()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = "http://127.0.0.1:%d" % args.port
    print("设备医生·手机版已启动：%s" % url)
    print("提示：服务只监听本机回环地址，局域网内其他设备无法访问。")
    if args.open:
        try:
            subprocess.Popen(["termux-open-url", url])
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
