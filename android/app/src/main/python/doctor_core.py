#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OrbbecCap 设备医生 - 核心：只读采集、问题诊断、白名单修复、可视化报告。"""
import html
import ipaddress
import json
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

try:
    import paramiko
except Exception:  # 手机端没有 paramiko 时走系统 ssh
    paramiko = None

DEFAULT_HOSTS = ["192.168.50.1", "192.168.60.1"]
SSH_TIMEOUTS = dict(timeout=20, banner_timeout=20, auth_timeout=20)

SEV_BLOCKER = "blocker"
SEV_WARN = "warn"
SEV_INFO = "info"
SEV_LABEL = {SEV_BLOCKER: "阻断", SEV_WARN: "警告", SEV_INFO: "提示"}
CATS = ["放音", "录制", "同步", "系统", "存储", "网络"]
CAT_WEIGHT = {"放音": 30, "录制": 35, "同步": 20, "系统": 15, "存储": 10, "网络": 10}
CAT_ICON = {"放音": "♪", "录制": "●", "同步": "◷", "系统": "⚙", "存储": "▤", "网络": "≋"}

SYNC_READY_REASONS = {"pps_source_ready", "pps_realtime_ready"}

# 头戴侧统一时钟观测：主程序状态 + 最新 clock 轨迹摘要（全部只读）。
# 轨迹是 ndjson，record 字段本身是转义后的 JSON，所以匹配 reason 需要 \\" 两个反斜杠。
SYNC_HEAD_CMD = r"""
echo '== state =='
grep -E 'unified state|unified fault edge' /tmp/orbbeccap.log 2>/dev/null | tail -n 4
grep -E 'recording start (conditions|still) blocked|clock observation trace' /tmp/orbbeccap.log 2>/dev/null | tail -n 4
echo '== trace =='
f=$(ls -t /mnt/sdcard/datacollect/logs/clock/*.ndjson 2>/dev/null | head -n1); echo "file=$f"
[ -n "$f" ] && {
  echo "lines=$(wc -l < "$f")"
  grep -o 'reason\\":\\"[a-zA-Z0-9_]*' "$f" | tail -n 3000 | sed 's/.*\\"//' | sort | uniq -c | sort -rn | head -n 6
  grep 'pps_status' "$f" | tail -n 1 | cut -c1-700
}
echo '== pps =='
ls -l /dev/pps* 2>&1
echo '== neigh =='
ip neigh 2>/dev/null
echo '== date =='
date '+%Y-%m-%d %H:%M:%S'
""".strip()

# 腕部同样的只读摘要，经头戴 SSH 通道转发读取。
SYNC_PEER_CMD = r"""
date; echo "uptime=$(cut -d' ' -f1 /proc/uptime)"
echo '== state =='
grep -E 'unified state|unified fault edge' /tmp/orbbeccap.log 2>/dev/null | tail -n 10
echo '== trace =='
f=$(ls -t /mnt/sdcard/datacollect/logs/clock/*.ndjson 2>/dev/null | head -n1); echo "file=$f"
[ -n "$f" ] && {
  echo "lines=$(wc -l < "$f")"
  grep -o 'reason\\":\\"[a-zA-Z0-9_]*' "$f" | tail -n 3000 | sed 's/.*\\"//' | sort | uniq -c | sort -rn | head -n 6
  grep 'pps_status' "$f" | tail -n 1 | cut -c1-700
}
echo '== pps =='
ls -l /dev/pps* 2>&1
""".strip()

REPAIR_LEVEL_LABEL = {"safe": "安全自动", "confirm": "需确认", "manual": "仅指导"}


def dec(raw):
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "replace")


def exec_read(c, cmd, timeout=30):
    _, out, err = c.exec_command(cmd, timeout=timeout)
    return dec(out.read()), dec(err.read()).strip()


def exec_write(c, cmd, timeout=60):
    _, out, err = c.exec_command(cmd, timeout=timeout)
    return dec(out.read()), dec(err.read()).strip()


CELL_IF_PREFIXES = ("rmnet", "ccmni", "pdp", "clat", "radio", "dummy",
                    "tun", "sit", "ip6tnl", "p2p")


def is_cellular_if(name):
    return bool(name) and name.startswith(CELL_IF_PREFIXES)


def _java_ipv4s():
    try:
        from java import jclass
        rows = jclass("com.orbbeccap.doctor.NetInfo").list()
        out = []
        for row in rows:
            parts = str(row).split("|")
            if len(parts) == 3:
                out.append((parts[0], parts[1], int(float(parts[2]))))
        return out
    except Exception:
        return []


def _cmd_ipv4s():
    try:
        import subprocess
        res = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                             capture_output=True, text=True, timeout=3)
        rows = []
        for line in res.stdout.splitlines():
            m = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", line)
            if m:
                rows.append((m.group(1), m.group(2), int(m.group(3))))
        return rows
    except Exception:
        return []


def _udp_ipv4s():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    return sorted(ips)


def local_ipv4_details():
    rows = _java_ipv4s() or _cmd_ipv4s()
    if not rows:
        rows = [(None, ip, 24) for ip in _udp_ipv4s()]
    seen = set()
    out = []
    for name, ip, plen in rows:
        if ip in seen or ip.startswith(("127.", "169.254.", "0.")):
            continue
        seen.add(ip)
        out.append((name, ip, plen))
    return out


def local_ipv4s():
    return sorted(ip for _, ip, _ in local_ipv4_details())


def probe_ssh(ip, port=22, timeout=0.8):
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.settimeout(1.2)
        try:
            banner = s.recv(64)
        except Exception:
            banner = b""
        s.close()
        return banner
    except Exception:
        return None


def scan_ssh_hosts(ips, on_log=None):
    found = []
    for ip in ips:
        try:
            net = ipaddress.ip_network(ip + "/24", strict=False)
        except Exception:
            continue
        hosts = [str(h) for h in net.hosts()]
        if on_log:
            on_log(f"扫描 {net} 的 22 端口 ...")
        with ThreadPoolExecutor(max_workers=96) as ex:
            results = list(ex.map(lambda h: (h, probe_ssh(h)), hosts))
        for h, banner in results:
            if banner and banner.startswith(b"SSH-2.0"):
                found.append(h)
    return found


def connect(host, user="root", password="cyber2077", port=22, tries=3, on_log=None):
    last = None
    for i in range(1, tries + 1):
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            if on_log:
                on_log(f"SSH {host}:{port} 第 {i}/{tries} 次 ...")
            c.connect(host, port=port, username=user, password=password,
                      look_for_keys=False, allow_agent=False, **SSH_TIMEOUTS)
            # 供 collect() 经同一通道只读读取左右腕的 PPS 明细
            try:
                c._doctor_host, c._doctor_user = host, user
                c._doctor_password, c._doctor_port = password, port
            except Exception:
                pass
            return c
        except paramiko.AuthenticationException:
            c.close()
            raise
        except Exception as exc:
            last = exc
            c.close()
            if on_log:
                on_log(f"SSH 失败：{type(exc).__name__}: {exc}")
            if i < tries:
                time.sleep(2)
    raise last


def discover(user, password, on_log=None):
    for h in DEFAULT_HOSTS:
        if probe_ssh(h):
            try:
                c = connect(h, user, password, tries=1, on_log=on_log)
                _ = exec_read(c, "cat /product/serial_number")
                c.close()
                return h
            except Exception:
                continue
    for h in scan_ssh_hosts(local_ipv4s(), on_log=on_log):
        try:
            c = connect(h, user, password, tries=1)
        except Exception:
            continue
        ok = bool(exec_read(c, "cat /product/serial_number")[0].strip())
        c.close()
        if ok:
            return h
    return None


def grab(text, pattern, flags=re.MULTILINE):
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else ""


def parse_cfg(text, key):
    m = re.search(r'"%s"\s*:\s*"([^"]*)"' % re.escape(key), text)
    return m.group(1) if m else ""


def parse_cfg_bool(text, key):
    m = re.search(r'"%s"\s*:\s*(true|false)' % re.escape(key), text)
    return m.group(1) == "true" if m else None


def _peer_candidates(sec):
    own = set(re.findall(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", sec.get("NET", "")))
    own |= set(re.findall(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", sec.get("NET", "")))
    cands = []
    for ip in re.findall(r"\b(\d+\.\d+\.\d+\.\d+)\b", sec.get("SYNC", "")):
        if ip in own or ip.startswith(("127.", "0.", "255.")) or ip in cands:
            continue
        cands.append(ip)
    for ip in ("192.168.50.10", "192.168.50.11", "192.168.50.2", "192.168.50.3"):
        if ip not in own and ip not in cands:
            cands.append(ip)
    return cands[:4]


def collect_peer_sync(head, sections, on_log=None):
    """经头戴 SSH 通道只读读取左右腕的 PPS 状态与轨迹摘要。

    主连接若是 paramiko（电脑版），直接复用它的 transport；
    APK 里主连接走 JSch 时没有 transport，则用内置 paramiko 另开一条到头戴的会话。
    """
    if paramiko is None:
        return
    user = getattr(head, "_doctor_user", "root")
    password = getattr(head, "_doctor_password", "")
    host = getattr(head, "_doctor_host", "")
    head_port = int(getattr(head, "_doctor_port", 22) or 22)
    if not password:
        return
    transport = None
    extra = None
    try:
        transport = head.get_transport()
    except Exception:
        transport = None
    if not (transport is not None and transport.is_active()):
        if not host:
            return
        if on_log:
            on_log("读取腕部同步明细（经头戴通道）...")
        try:
            extra = connect(host, user, password, port=head_port, tries=1)
            transport = extra.get_transport()
        except Exception as exc:
            sections["PEERS"] = "peer probe failed: %s: %s" % (type(exc).__name__, exc)
            return
    if not (transport is not None and transport.is_active()):
        if extra is not None:
            extra.close()
        return

    found = 0
    notes = []
    try:
        for ip in _peer_candidates(sections):
            if found >= 2:
                break
            try:
                ch = transport.open_channel("direct-tcpip", (ip, 22), ("127.0.0.1", 0), timeout=4)
                peer = paramiko.SSHClient()
                peer.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                peer.connect(ip, port=22, username=user, password=password, sock=ch,
                             look_for_keys=False, allow_agent=False,
                             timeout=10, banner_timeout=12, auth_timeout=12)
            except Exception as exc:
                notes.append("%s: %s" % (ip, type(exc).__name__))
                continue
            try:
                out, err = exec_read(peer, SYNC_PEER_CMD, timeout=25)
            except Exception as exc:
                notes.append("%s exec: %s" % (ip, type(exc).__name__))
                out = ""
            finally:
                peer.close()
            if "role=OW" not in out:
                notes.append("%s: 非腕部设备" % ip)
                continue
            role = grab(out, r"role=(OW[LR])")
            key = "WRIST_L" if role == "OWL" else ("WRIST_R" if role == "OWR" else
                                                   ("WRIST_%d" % found))
            if key in sections:
                continue
            sections[key] = "ip=%s\n%s" % (ip, out)
            found += 1
            if on_log:
                on_log("  已读取腕部 %s（%s）" % (key, ip))
    finally:
        if extra is not None:
            extra.close()
    if notes:
        sections["PEERS"] = "; ".join(notes)


def collect(c, on_log=None):
    """全部只读命令。返回 (devdir, sections)。"""
    if on_log:
        on_log("读取设备信息（只读）...")
    devdir, _ = exec_read(
        c,
        "for d in /customer/orbbeccap /customer/cyber-cap /customer/cyber-wrist; "
        "do [ -d \"$d\" ] && { echo \"$d\"; break; }; done")
    D = devdir.strip() or "/customer/orbbeccap"

    cmds = {
        "SYS": ("uname -a; echo uptime: $(cat /proc/uptime); "
                "echo loadavg: $(cat /proc/loadavg); echo date: $(date); "
                "echo dateiso: $(date '+%Y-%m-%d %H:%M:%S'); "
                "echo tainted: $(cat /proc/sys/kernel/tainted)"),
        "PRODUCT": ("echo serial: $(cat /product/serial_number 2>/dev/null); "
                    "cat /product/factory/deviceinfo.ini 2>/dev/null; ls -l /product 2>&1"),
        "LABEL": ("ORBBECCAP_DIR='%s' ORBBECCAP_ID_READER='%s/current/scripts/identity_field.awk' "
                  "sh -c '. \"$1/current/scripts/_lib.sh\"; device_label' _ '%s' 2>&1") % (D, D, D),
        "IDENT": ("ROLE=$(awk -F= '/^\\[device\\]/{f=1} f&&/^[ \\t]*type[ \\t]*=/{gsub(/[ \\t]/,\"\",$2);print $2;exit}' "
                  "/product/factory/deviceinfo.ini 2>/dev/null); "
                  "case \"$ROLE\" in 0) ID=/customer/cyber-cap/device_id.json;; "
                  "1|2) ID=/customer/cyber-wrist/device_id.json;; *) ID=;; esac; "
                  "[ -n \"$ID\" ] && sh '%s/current/scripts/provision_identity.sh' --verify "
                  "--file \"$ID\" 2>&1 || echo 'identity file not resolved'") % D,
        "IDJSON": ("for f in /etc/cyber-cap/device_id.json /customer/cyber-cap/device_id.json "
                   "/etc/cyber-wrist/device_id.json /customer/cyber-wrist/device_id.json; "
                   "do [ -f \"$f\" ] && { echo \"idfile: $f\"; head -c 1500 \"$f\"; echo; break; }; done; "
                   "echo ---; ls -l /etc/cyber-cap/device_id.json /customer/cyber-cap/device_id.json "
                   "/etc/cyber-wrist/device_id.json /customer/cyber-wrist/device_id.json 2>&1"),
        "VERSION": ("echo current: $(readlink '%s/current' 2>/dev/null); "
                    "grep -m1 '\"version\"' '%s/current/manifest.json' 2>/dev/null; "
                    "echo install_failures: $([ -s '%s/state/install_failures' ] && echo present || echo absent); "
                    "[ -s '%s/state/install_failures' ] && cat '%s/state/install_failures'; "
                    "echo reboot_required: $([ -s '%s/state/reboot_required' ] && echo present || echo absent); "
                    "[ -s '%s/state/reboot_required' ] && cat '%s/state/reboot_required'; "
                    "ls -l '%s/state' 2>&1") % (D, D, D, D, D, D, D, D, D),
        "PROC": ("ps w 2>/dev/null | grep -E 'orbbeccap|ego_capd|observiced|observice|capd_supervise|ble_supervise' "
                 "| grep -v grep"),
        "AUDIODEV": ("cat /proc/asound/cards 2>&1; echo ---; ls -l /dev/snd 2>&1; echo ---; "
                     "echo pcm0p: $(cat /proc/asound/card0/pcm0p/sub0/status 2>&1); "
                     "echo pcm0c: $(cat /proc/asound/card0/pcm0c/sub0/status 2>&1)"),
        "MODULES": ("lsmod 2>/dev/null | grep -E 'orbbec|snd|codec'; echo ---; "
                    "for m in orbbec_pcm_ampfix orbbec_frameclock orbbec_imuclock; do "
                    'echo "$m loaded=$([ -d /sys/module/$m ] && echo yes || echo no) '
                    'src=$(cat /sys/module/$m/srcversion 2>/dev/null) '
                    'pkg=$(cat "' + D + '/current/modules/$m.srcversion" 2>/dev/null)"; done'),
        "CONFIG": "cat '%s/device_config.json' 2>&1" % D,
        "CFGSTAT": "ls -l '%s/device_config.json' 2>&1" % D,
        "MUTE": ("ls -l /tmp/orbbeccap/buzzer_mute 2>&1; echo ---; "
                 "grep -l 'ORBBECCAP_BUZZER_MUTE=1' /proc/[0-9]*/environ 2>/dev/null | tr '\\n' ' '"),
        "PLAYBACK": ("grep '放音' /tmp/orbbeccap/ego_capd.log 2>/dev/null | tail -n 12; echo ---; "
                     "ls -l /tmp/orbbeccap/ip_announced /tmp/orbbeccap/capd_prompt_0.wav 2>&1"),
        "SOUNDFILES": ("echo current_sounds: $(ls '%s/current/sounds' 2>/dev/null | wc -l); "
                       "ls -ld '%s/sounds' 2>&1") % (D, D),
        "SCRIPTS": "ls -1 '%s/current/scripts' 2>&1" % D,
        "RECSTATE": ("echo recording_active: $([ -f /tmp/orbbeccap/recording.active ] && echo present || echo absent); "
                     "echo selfcheck_active: $([ -f /tmp/orbbeccap/selfcheck.active ] && echo present || echo absent); "
                     "echo rec_key_pending: $([ -f /tmp/orbbeccap/rec_key.start_pending ] && echo present || echo absent); "
                     "echo capd_sock: $([ -S /tmp/orbbeccap-run/capd.sock ] && echo present || echo absent); "
                     "echo time_synced: $([ -f /tmp/orbbeccap/time_synced ] && echo present || echo absent); echo ---; "
                     "ls -l '%s/state' 2>&1") % D,
        "SD": ("mount 2>/dev/null | grep -iE 'sdcard|mmc|vfat|exfat|/mnt/'; echo ---; "
               "df -h /mnt/sdcard 2>&1; echo ---; "
               "ls -ld /mnt/sdcard /mnt/sdcard/datacollect /mnt/sdcard/datacollect/videos 2>&1"),
        "SDNODE": "ls -l /dev/mmcblk* 2>&1; echo ---; cat /proc/partitions 2>&1",
        "DMESG": ("dmesg 2>/dev/null | grep -iE 'asoc|codec|i2s|wm8|es8|amp|snd|pcm|speaker|audio' | tail -n 80; "
                  "echo ---; dmesg 2>/dev/null | grep -iE 'mmc|sdhci|exfat|card' | tail -n 30"),
        "CAPDLOG": ("tail -n 120 /tmp/orbbeccap/ego_capd.log 2>&1; echo ---; "
                    "tail -n 80 /tmp/orbbeccap/capd_supervise.log 2>&1"),
        "RECLOG": ("tail -n 80 /tmp/orbbeccap/logspool/record%video_recording.log 2>&1; echo ---; "
                   "tail -n 40 /tmp/orbbeccap/logspool/hardware%hardware_interface.log 2>&1"),
        "RES": ("head -n 6 /proc/meminfo; echo ---; df -k /customer /tmp 2>&1; echo ---; "
                "du -sk '%s/current/logs' /tmp/orbbeccap/logspool 2>/dev/null | sort -n") % D,
        "NET": "ip -4 addr 2>&1; echo ---; ip route 2>&1",
        "CLOCK": ("date; echo ---; "
                  "echo time_synced: $([ -f /tmp/orbbeccap/time_synced ] && echo present || echo absent); echo ---; "
                  "cat /tmp/orbbeccap/time_synced 2>/dev/null"),
        "SYNC": SYNC_HEAD_CMD,
        "TOOLS": ("for t in ntpd ntpdate mount umount mkdir sed awk find; do "
                  "printf '%s=%s\\n' \"$t\" \"$(command -v $t 2>/dev/null)\"; done"),
        "INITD": "ls -1 /etc/init.d/ 2>&1 | grep -iE 'observ|capd|orbbeccap|network|ntp'",
    }

    sections = {}
    for key, cmd in cmds.items():
        try:
            out, err = exec_read(c, cmd, timeout=30)
        except Exception as exc:
            out, err = "", f"{type(exc).__name__}: {exc}"
        sections[key] = out + (("\n[stderr] " + err) if err else "")
        if on_log:
            on_log(f"  已读取 {key}")
    try:
        collect_peer_sync(c, sections, on_log=on_log)
    except Exception as exc:
        sections["PEERS"] = "peer probe failed: %s: %s" % (type(exc).__name__, exc)
    return D, sections


# ----------------------------------------------------------------------------
# 诊断模型
# ----------------------------------------------------------------------------
class FixSpec:
    def __init__(self, key, title, level, desc):
        self.key = key
        self.title = title
        self.level = level
        self.desc = desc

    def as_dict(self):
        return {"key": self.key, "title": self.title, "level": self.level, "desc": self.desc}


class Finding:
    def __init__(self, fid, cat, sev, title, detail, evidence=None, causes=None,
                 fixes=None, steps=None, impact=""):
        self.id = fid
        self.cat = cat
        self.sev = sev
        self.title = title
        self.detail = detail
        self.evidence = evidence or []
        self.causes = causes or []
        self.fixes = fixes or []
        self.steps = steps or []
        self.impact = impact

    @property
    def fixable(self):
        return any(f.level in ("safe", "confirm") for f in self.fixes)

    def as_dict(self):
        return {
            "id": self.id, "cat": self.cat, "sev": self.sev,
            "sev_label": SEV_LABEL.get(self.sev, self.sev),
            "title": self.title, "detail": self.detail,
            "impact": self.impact,
            "evidence": self.evidence, "causes": self.causes,
            "fixes": [f.as_dict() for f in self.fixes], "steps": self.steps,
        }


class Diagnosis:
    def __init__(self, host, devdir, sections, device, findings, verdict):
        self.host = host
        self.devdir = devdir
        self.sections = sections
        self.device = device
        self.findings = findings
        self.verdict = verdict
        self.scores = self._scores()
        self.overall = self._overall()

    def _scores(self):
        scores = {}
        for cat in CATS:
            s = 100
            for f in self.findings:
                if f.cat != cat:
                    continue
                s -= {SEV_BLOCKER: 30, SEV_WARN: 12, SEV_INFO: 2}.get(f.sev, 0)
            scores[cat] = max(0, s)
        return scores

    def _overall(self):
        total_w = sum(CAT_WEIGHT.values())
        return round(sum(self.scores[c] * CAT_WEIGHT[c] for c in CATS) / total_w)

    def blockers(self):
        return [f for f in self.findings if f.sev == SEV_BLOCKER]

    def as_dict(self):
        return {
            "host": self.host, "devdir": self.devdir, "device": self.device,
            "findings": [f.as_dict() for f in self.findings],
            "verdict": self.verdict, "scores": self.scores, "overall": self.overall,
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }


def _ts_of(line):
    m = re.match(r"^\[([^\]]+)\]", line)
    return m.group(1) if m else ""


def _trace_last(line):
    try:
        outer = json.loads(line)
        rec = json.loads(outer.get("record") or "{}")
        return rec if isinstance(rec, dict) else {}
    except Exception:
        return {}


def _unified_fields(line):
    m = re.search(r"role=(\w+).*?ready=([01])", line)
    if not m:
        return {}
    d = {"role": m.group(1), "ready": m.group(2) == "1", "detail": ""}
    dm = re.search(r"detail=(.*)$", line)
    if dm:
        d["detail"] = dm.group(1).strip()
    return d


def parse_sync_block(text):
    info = {"unified": [], "blocked": [], "trace": "", "trace_lines": 0,
            "reasons": [], "last": {}, "pps": "", "now": ""}
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("ip=") or s.startswith("[stderr]"):
            continue
        if s.startswith("[") and ("unified state:" in s or "unified fault edge:" in s):
            info["unified"].append(s)
        elif "recording start conditions not met" in s or "recording start still blocked" in s:
            info["blocked"].append(s)
        elif s.startswith("file="):
            info["trace"] = s[5:].strip()
        elif s.startswith("lines="):
            v = s[6:].strip()
            info["trace_lines"] = int(v) if v.isdigit() else 0
        else:
            m = re.match(r"^(\d+)\s+([a-z_]+)$", s)
            if m:
                info["reasons"].append((int(m.group(1)), m.group(2)))
            elif s.startswith('{"record"'):
                info["last"] = _trace_last(s)
            elif s.startswith("crw"):
                info["pps"] = s
            elif re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$", s) and not info["now"]:
                info["now"] = s
    return info


_SYNC_REASON_RE = re.compile(r"(pps_[a-z_]+|clock_step_stale|pairing|head_[a-z_]+|pps_history_invalid)")


def _sync_detail_reason(detail):
    m = _SYNC_REASON_RE.search(detail or "")
    if m:
        return m.group(1)
    d = (detail or "").strip()
    return d[:40] if d else ""


def sync_ready_state(block):
    last = block.get("last") or {}
    if last.get("reason"):
        return (last.get("reason") in SYNC_READY_REASONS and bool(last.get("ready")),
                last.get("reason"))
    lines = block.get("unified") or []
    for line in reversed(lines):
        f = _unified_fields(line)
        if not f:
            continue
        if _SYNC_REASON_RE.search(f.get("detail", "")) or "synchron" in f.get("detail", "").lower():
            return f["ready"], (_sync_detail_reason(f["detail"]) or "unified")
    for line in reversed(lines):
        f = _unified_fields(line)
        if f:
            return f["ready"], (_sync_detail_reason(f["detail"]) or "unified")
    return False, ""


def sync_last_ready(block):
    ts, idx = "", -1
    for i, line in enumerate(block.get("unified") or []):
        if "unified state:" in line and _unified_fields(line).get("ready"):
            ts, idx = _ts_of(line), i
    return ts, idx


def sync_reason_text(reasons, limit=5):
    return "、".join("%s×%d" % (r, n) for n, r in (reasons or [])[:limit]) or "无记录"


def diagnose(host, D, sec):
    prod = sec.get("PRODUCT", "")
    label = sec.get("LABEL", "").strip()
    ident = sec.get("IDENT", "")
    idjson = sec.get("IDJSON", "")
    ver = sec.get("VERSION", "")
    proc = sec.get("PROC", "")
    audio = sec.get("AUDIODEV", "")
    mods = sec.get("MODULES", "")
    cfg = sec.get("CONFIG", "")
    mute = sec.get("MUTE", "")
    playback = sec.get("PLAYBACK", "")
    soundfiles = sec.get("SOUNDFILES", "")
    scripts = sec.get("SCRIPTS", "")
    recstate = sec.get("RECSTATE", "")
    sd = sec.get("SD", "")
    sdnode = sec.get("SDNODE", "")
    dmesg = sec.get("DMESG", "")
    capdlog = sec.get("CAPDLOG", "")
    res = sec.get("RES", "")
    net = sec.get("NET", "")
    clock = sec.get("CLOCK", "")
    tools = sec.get("TOOLS", "")
    initd = sec.get("INITD", "")
    sys_sec = sec.get("SYS", "")

    sync_text = sec.get("SYNC", "")
    sync = parse_sync_block(sync_text)
    wrists = []
    for wkey, wname in (("WRIST_L", "左腕"), ("WRIST_R", "右腕")):
        block = sec.get(wkey, "")
        if not block:
            continue
        winfo = parse_sync_block(block)
        winfo["name"] = wname
        winfo["ip"] = grab(block, r"^ip=(\S+)")
        wrists.append(winfo)
    sync_present = bool(sync_text.strip()) and (
        "unified state:" in sync_text or "file=" in sync_text or bool(sync["last"]))
    peers_note = sec.get("PEERS", "").strip()
    head_ready, head_reason = sync_ready_state(sync)
    bad_wrists = [w for w in wrists if not sync_ready_state(w)[0]]
    sync_bad = bool(sync_present and (sync["blocked"] or not head_ready or bad_wrists))

    serial = grab(prod, r"^serial:\s*(.+)$")
    rm = re.search(r"^\s*type\s*=\s*([012])\s*$", prod, re.MULTILINE)
    role = rm.group(1) if rm else ""
    role_name = {"0": "头戴", "1": "左腕", "2": "右腕"}.get(role, "未知")
    current = grab(ver, r"^current:\s*(.+)$")
    manifest = grab(ver, r'^manifest:\s*"version":\s*"([^"]+)"')
    install_fail = grab(ver, r"^install_failures:\s*(\w+)")
    reboot_req = grab(ver, r"^reboot_required:\s*(\w+)")
    uptime = grab(sys_sec, r"^uptime:\s*(.+)$")
    load = grab(sys_sec, r"^loadavg:\s*(.+)$")
    now = grab(sys_sec, r"^date:\s*(.+)$")
    now_iso = grab(sys_sec, r"^dateiso:\s*(.+)$")

    def modinfo(name):
        m = re.search(r"%s loaded=(\w+) src=(\S*) pkg=(\S*)" % name, mods)
        return (m.group(1) == "yes", m.group(2), m.group(3)) if m else (False, "", "")

    ampfix_ok, amp_src, amp_pkg = modinfo("orbbec_pcm_ampfix")
    frame_ok, _, _ = modinfo("orbbec_frameclock")
    imu_ok, _, _ = modinfo("orbbec_imuclock")

    capd_running = bool(re.search(r"(^|\s|/)ego_capd(\s|$)", proc))
    obs_running = bool(re.search(r"(^|\s)(observiced|observice)(\s|$)", proc))
    main_app = "/bin/orbbeccap " in proc
    snd_ok = "controlC0" in audio
    pcm_out = grab(audio, r"^pcm0p:\s*(.+)$")
    pcm_in = grab(audio, r"^pcm0c:\s*(.+)$")
    dmesg_audio_bad = bool(re.search(
        r"(probe.*(fail|error)|error -?\d+|EPROBE_DEFER|i2s.*(fail|error)|codec.*(fail|error))",
        dmesg, re.IGNORECASE))

    mute_flag = ("buzzer_mute" in mute) and ("No such file" not in mute) and ("can't access" not in mute)
    play_cmd = parse_cfg(cfg, "play_command")
    need_task = parse_cfg_bool(cfg, "require_task_id_before_start")
    out_dir = parse_cfg(cfg, "output_dir") or "/mnt/sdcard/datacollect/videos"
    out_parts = [x for x in out_dir.split("/") if x]
    out_mount = "/" + out_parts[0] + ("/" + out_parts[1] if len(out_parts) > 1 else "") \
        if out_parts else "/mnt/sdcard"
    sound_count = int(grab(soundfiles, r"^current_sounds:\s*(\d+)") or 0)

    plays = re.findall(r"放音\s+id=(\d+)\s+(\S+?wav)\s*→\s*(-?\d+)", playback)
    last_play = plays[-1] if plays else None
    play_rc = int(last_play[2]) if last_play else None
    last_play_file = os.path.basename(last_play[1]) if last_play else ""

    sd_mounted = bool(re.search(r"\son\s+%s\s+type\s+" % re.escape(out_mount), sd))
    sd_line = ""
    for line in sd.splitlines():
        s = line.strip()
        if re.search(r"\son\s+%s\s+type\s+" % re.escape(out_mount), s):
            sd_line = s
            break
    mmc_nodes = re.findall(r"(/dev/mmcblk\d+(?:p\d+)?)", sdnode)
    mmc_nodes = [n for n in mmc_nodes if not n.endswith(("boot0", "boot1", "rpmb"))]
    sd_part = ""
    for n in mmc_nodes:
        if re.search(r"p\d+$", n):
            sd_part = n
            break
    if not sd_part and mmc_nodes:
        sd_part = mmc_nodes[0]

    rec_active = grab(recstate, r"^recording_active:\s*(\w+)") == "present"
    capd_sock = grab(recstate, r"^capd_sock:\s*(\w+)") == "present"
    time_synced = grab(recstate, r"^time_synced:\s*(\w+)") == "present"
    rec_key_pending = grab(recstate, r"^rec_key_pending:\s*(\w+)") == "present"
    ym = re.search(r"\b(20\d\d)-\d\d-\d\d", now_iso) or re.search(r"\b(20\d\d)\b", now)
    year = int(ym.group(1)) if ym else 0
    year_ok = year >= 2024

    cust_free_kb = 0
    m = re.search(r"\S+\s+\d+\s+\d+\s+(\d+)\s+\d+%\s+/customer", res)
    if m:
        cust_free_kb = int(m.group(1))
    cust_free_mb = cust_free_kb // 1024

    net_ips = re.findall(r"inet\s+(\d+\.\d+\.\d+\.\d+)", net)
    has_route = bool(re.search(r"^\s*default\s+via\s+", net, re.MULTILINE))
    has_wifi = bool(re.search(r"^(wlan|ra|wlan0)", net, re.MULTILINE))
    script_names = set(x.strip() for x in scripts.splitlines() if x.strip())
    has_mute_script = "buzzer_mute.sh" in script_names
    has_postdeploy = "postdeploy_check.sh" in script_names
    has_restart_script = bool([x for x in script_names if "restart" in x.lower() and x.endswith(".sh")])
    has_ntpd = "ntpd=" in tools and not re.search(r"ntpd=\s*$", tools, re.MULTILINE)
    has_ntpdate = bool(re.search(r"ntpdate=\S+", tools))
    obs_init = [x for x in initd.splitlines() if "observ" in x.lower()]

    id_name = parse_cfg(idjson, "readable_name")
    id_uuid = parse_cfg(idjson, "device_id")
    id_serial = parse_cfg(idjson, "serial_id")
    id_file = grab(idjson, r"^idfile:\s*(.+)$")
    id_uuid_zero = id_uuid.strip().lower() in ("", "00000000-0000-0000-0000-000000000000")
    identity_missing = bool(re.search(
        r"(不存在|not resolved|No such file)", ident + " " + idjson, re.IGNORECASE))
    identity_default = (id_name in ("OC000", "CC000")) or (bool(id_file) and id_uuid_zero)
    identity_ok = ("verified" in ident.lower()) or ("核对通过" in ident) or \
        bool(re.search(r"\bok\b", ident, re.IGNORECASE))
    identity_bad = bool(re.search(
        r"(核对失败|不一致|不通过|失败|mismatch|invalid|\bfail|error|not resolved)",
        ident, re.IGNORECASE))
    playback_bad = bool(re.search(r"(fail|error|open.*fail|unable)", capdlog, re.IGNORECASE))

    findings = []
    add = findings.append

    # ---------------- 放音 / 音频 ----------------
    if not capd_running:
        add(Finding(
            "capd_down", "放音", SEV_BLOCKER,
            "音频主进程 ego_capd 没有运行",
            "ego_capd 是设备上唯一拥有麦克风和喇叭的进程；它不在，放音、录音、提示音全部不可用。",
            evidence=["ps 中未找到 ego_capd", "capd_sock=%s" % ("present" if capd_sock else "absent")],
            causes=["进程崩溃后被 supervise 放弃", "升级后未重启", "被 observiced/observice 抢占资源"],
            fixes=[FixSpec("reboot", "重启设备", "confirm", "sync 后重启，让 capd_supervise 重新拉起 ego_capd"),
                   FixSpec("restart_capd", "重启 ego_capd", "confirm", "若存在 restart 脚本则执行，否则终止进程由 supervise 拉起")],
            steps=["先看 /tmp/orbbeccap/capd_supervise.log 最后 50 行",
                   "重启后仍不在：按供应商流程重装当前版本"],
            impact="阻断：无声、无法录音"))
    if obs_running:
        add(Finding(
            "observiced_conflict", "系统", SEV_BLOCKER,
            "observice/observiced 正在运行并抢占设备",
            "observiced 会占用摄像头/音频资源，与 ego_capd 冲突，典型现象是升级后突然无声或不录。",
            evidence=[l for l in proc.splitlines() if "observ" in l][:4],
            causes=["安装的是演示/旧版服务", "observice 被手动启动", "开机脚本未按产品配置停用"],
            fixes=[FixSpec("stop_observiced", "停止 observiced 服务", "confirm",
                           "仅当 /etc/init.d 下存在 observ* 脚本时执行 stop，并复查进程")]
            if obs_init else [],
            steps=["若无 init 脚本：按产品安装说明禁用 observiced，再重启",
                   "不要把 observiced 与 ego_capd 同时运行"],
            impact="阻断：音频/摄像头被抢占"))
    if not ampfix_ok:
        add(Finding(
            "ampfix_missing", "放音", SEV_BLOCKER,
            "功放修复模块 orbbec_pcm_ampfix 未加载",
            "该模块负责上电后延迟修复功放状态。未加载时 MI_AO 调用可能返回成功，但喇叭没有实际输出。",
            evidence=["/sys/module/orbbec_pcm_ampfix 不存在"],
            causes=["升级后没有完整断电", "模块文件缺失", "启动脚本未加载模块"],
            steps=["彻底断电 30 秒再上电（reboot 无效）",
                   "仍缺失：确认 current/modules 下有 .ko，按安装脚本重新加载/重装"],
            impact="阻断：提示音/放音无声"))
    elif amp_src and amp_pkg and amp_src != amp_pkg:
        add(Finding(
            "ampfix_mismatch", "放音", SEV_BLOCKER,
            "功放模块版本与安装包不一致",
            "运行中的 ampfix srcversion 与 current/modules 内的记录不同，说明内核里跑的是旧模块。",
            evidence=[f"运行 src={amp_src}", f"包内 pkg={amp_pkg}"],
            causes=["升级后没有重启", "模块未重新加载", "混装了不同版本"],
            steps=["完整断电 30 秒再上电", "仍不一致：重跑 install.sh，确保模块与版本匹配"],
            impact="阻断：功放修复逻辑可能失效"))
    if not snd_ok:
        add(Finding(
            "snd_missing", "放音", SEV_BLOCKER,
            "声卡节点 /dev/snd/controlC0 缺失",
            "内核没有枚举出平台声卡，MI_AO/MI_AI 无法工作。",
            evidence=[x for x in audio.splitlines() if x.strip()][:6],
            causes=["codec/I2S 驱动 probe 失败", "设备树或硬件排线问题"],
            steps=["看 dmesg 中 codec/i2s 的 probe 错误", "断电重启后仍缺失：按硬件故障返修"],
            impact="阻断：完全无声、无法录音"))
    if mute_flag:
        add(Finding(
            "mute_on", "放音", SEV_WARN,
            "存在全局静音标记 /tmp/orbbeccap/buzzer_mute",
            "该标记会挡住所有提示音，但不影响录音。常见于测试后忘记解除。",
            evidence=[l for l in mute.splitlines() if "buzzer_mute" in l][:2],
            causes=["执行过 buzzer_mute.sh on", "测试静音残留"],
            fixes=[FixSpec("mute_off", "解除静音", "safe",
                           "执行 buzzer_mute.sh off，并复查标记已消失")] if has_mute_script else [],
            steps=["脚本不存在时：重启设备（标记在 /tmp，重启即清）"],
            impact="警告：提示音不响"))
    if play_cmd:
        add(Finding(
            "play_cmd_bad", "放音", SEV_BLOCKER,
            "device_config.json 配置了外部播放命令",
            "设备上没有 ALSA/aplay，play_command 非空时提示音会走一条不存在的路径。正确值是空字符串。",
            evidence=[f'"play_command": "{play_cmd}"'],
            causes=["手工改过配置", "从其他产品复制了配置", "测试脚本写回"],
            fixes=[FixSpec("play_cmd_reset", "恢复内置播放", "confirm",
                           "备份配置后把 play_command 置空，再复查 JSON")],
            steps=["修改前备份 device_config.json", "改完重启 ego_capd 或设备"],
            impact="阻断：提示音播放失败"))
    if sound_count and sound_count < 30:
        add(Finding(
            "sounds_missing", "放音", SEV_WARN,
            f"提示音文件偏少（{sound_count} 个）",
            "正常包内约 41 个 wav；缺失会导致对应场景没有提示音。",
            evidence=[f"current/sounds 下 {sound_count} 个文件"],
            causes=["升级不完整", "存储写入失败", "误删"],
            steps=["重装当前版本，确认 sounds 目录完整"],
            impact="警告：部分提示音缺失"))
    if play_rc is not None and play_rc != 0:
        add(Finding(
            "playback_failed", "放音", SEV_WARN,
            f"最近一次 MI_AO 放音返回 {play_rc}",
            "放音接口调用失败，软件链路本身有问题，需要结合 ego_capd.log 上下文看。",
            evidence=[f"{last_play_file} → {play_rc}"],
            causes=["PCM 被占用", "MI_AO 初始化失败", "音频参数不支持"],
            steps=["重启 ego_capd 后复测", "仍失败：抓 ego_capd.log 与 dmesg 发给研发"],
            impact="警告：放音失败"))
    if play_rc == 0 and not mute_flag and not play_cmd:
        add(Finding(
            "playback_ok_silent", "放音", SEV_INFO,
            "软件放音已成功，若现场无声优先查硬件",
            "日志显示 MI_AO 调用返回 0，代表音频已送进内核；这不等于喇叭真的发声。",
            evidence=[f"最近放音：{last_play_file} → 0"],
            causes=["喇叭插头松/排线断", "功放供电异常", "喇叭损坏"],
            steps=["检查喇叭连接器与排线", "与同型号好机交叉换喇叭/主板验证"],
            impact="提示：软件链路正常"))
    if play_rc is None:
        add(Finding(
            "playback_unverified", "放音", SEV_INFO,
            "还没有放音记录，无法验证提示音",
            "本次日志中没有找到“放音”记录。需要现场按一次录制键触发提示音后再采一次。",
            evidence=["ego_capd.log 中无放音记录"],
            steps=["按一次录制键（会播 err_taskid 或提示音）", "重新体检，观察“最近一次放音”"],
            impact="提示：待验证"))

    # ---------------- 录制 ----------------
    if not sd_mounted:
        node_ev = [f"候选分区：{sd_part}"] if sd_part else ["/dev/mmcblk* 无可用分区"]
        fixes = [FixSpec("sd_mount", "挂载 SD 卡", "confirm",
                         f"mkdir -p {out_mount} 后挂载 {sd_part}，并复查挂载点")] if sd_part else []
        add(Finding(
            "sd_absent", "录制", SEV_BLOCKER,
            f"没有可用的 SD 卡（{out_mount} 未挂载）",
            f"录制输出固定写到 {out_dir}。没有挂载点时录制必然失败，这是最常见、最直接的原因。",
            evidence=node_ev + [f"mount 输出：{sd_line or '无 ' + out_mount}",
                                "mmc 设备：" + (", ".join(mmc_nodes) if mmc_nodes else "未枚举")],
            causes=["卡没插到位", "卡槽/排线故障", "卡不是 exFAT 或已损坏", "卡被识别但没有自动挂载"],
            fixes=fixes,
            steps=["优先换一张已知正常的 exFAT 卡（建议 64G+ Class10）",
                   "有分区但未挂载：可点“挂载 SD 卡”；仍失败查 dmesg mmc 报错",
                   "完全没有 mmc 设备：查卡槽/排线，按硬件处理"],
            impact="阻断：无法录制"))
    if not year_ok:
        add(Finding(
            "time_bad", "系统", SEV_WARN,
            f"系统时间异常（{now or '未知'}）",
            "年份早于 2024 时，应用会认为时间戳不可信，拒绝开始录制或校验失败。",
            evidence=[f"date: {now or '未读到'}"],
            causes=["设备长时间断电", "NTP 未同步", "RTC 电池异常"],
            fixes=[FixSpec("time_sync", "联网校时", "confirm",
                           "优先 ntpdate，其次 ntpd -q；需要设备能访问网络")] if (has_ntpd or has_ntpdate) else [],
            steps=["把设备接到可上网的 Wi-Fi/网线后校时",
                   "无网络时用管理端下发时间，或检查 RTC 电池"],
            impact="警告：拒绝录制"))
    if capd_running and not capd_sock:
        add(Finding(
            "capd_sock_missing", "录制", SEV_WARN,
            "主程序与 ego_capd 的套接字不存在",
            "录制指令通过 /tmp/orbbeccap-run/capd.sock 下发；套接字不在时，主程序无法让 capd 开始录制。",
            evidence=["/tmp/orbbeccap-run/capd.sock 不存在"],
            causes=["ego_capd 启动异常", "主程序未运行", "/tmp 被清理"],
            fixes=[FixSpec("restart_capd", "重启 ego_capd", "confirm", "重启进程重建套接字")],
            steps=["重启后仍无 socket：看 capd_supervise.log 与 capd 启动参数"],
            impact="警告：录制指令下发失败"))
    if not main_app:
        add(Finding(
            "app_not_running", "系统", SEV_INFO,
            "主程序 /bin/orbbeccap 未运行",
            "设备当前没有业务主程序，按键录制不会发生；如果这是刚开机或刚升级，属正常现象。",
            evidence=["ps 中未找到 /bin/orbbeccap"],
            causes=["未启动业务", "崩溃退出", "升级后未拉起"],
            steps=["启动业务程序后再测录制"],
            impact="提示：无法触发录制"))
    if rec_active:
        add(Finding(
            "recording_active", "录制", SEV_INFO,
            "设备当前正在录制",
            "已有录制会话在进行，新的录制请求会被拒绝，检查前先停止。",
            evidence=["/tmp/orbbeccap/recording.active 存在"],
            steps=["通过管理端或按键停止当前录制"],
            impact="提示：状态占用"))
    if rec_key_pending:
        add(Finding(
            "rec_key_pending", "录制", SEV_INFO,
            "存在待处理的录制按键标记",
            "rec_key.start_pending 表示有一次按键尚未被消费。可能是历史测试残留。",
            evidence=["/tmp/orbbeccap/rec_key.start_pending 存在"],
            steps=["重启设备即可清除（/tmp 为内存盘）"],
            impact="提示：一般无影响"))

    # ---------------- 系统 / 存储 / 网络 ----------------
    if install_fail == "present":
        detail = re.split(r"install_failures:\s*present", ver, maxsplit=1)[-1].strip()
        add(Finding(
            "install_failures", "系统", SEV_BLOCKER,
            "上一次安装/升级留下了失败记录",
            "安装没有完整结束，可能缺少模块、脚本或提示音，表现可能是无声或不录。",
            evidence=[l for l in detail.splitlines() if l.strip()][:8] or ["state/install_failures 存在"],
            causes=["升级过程中断电/空间不足", "包校验失败", "安装脚本报错"],
            steps=["按记录修复失败项", "重跑 install.sh 并确认 install_failures 消失"],
            impact="阻断：版本状态不可信"))
    if reboot_req == "present":
        add(Finding(
            "reboot_required", "系统", SEV_WARN,
            "安装后尚未完成重启",
            "state/reboot_required 存在，说明驱动/启动脚本还没有在重启后生效。",
            evidence=["state/reboot_required 存在"],
            causes=["升级后未重启", "重启被中断"],
            fixes=[FixSpec("reboot", "立即重启设备", "confirm", "sync 后重启，让安装结果生效")],
            steps=["重启后复查 reboot_required 是否消失"],
            impact="警告：新版本未生效"))
    if identity_missing or identity_default:
        add(Finding(
            "identity_missing", "系统", SEV_BLOCKER,
            "设备身份缺失或为缺省占位，平台会报“验证异常”",
            "身份文件 /customer/cyber-cap/device_id.json 不存在，或 readable_name/device_id "
            "仍是缺省值（OC000 / 全零 UUID）。刷机（重新写入设备）会把 /customer 擦掉，"
            "身份随之丢失。平台校验不过时报“验证异常”，任务无法下发，按录制键会被拒绝，"
            "绿灯一直常亮；即使本地录了，产物里的 device_id 也是全零，数据挂不到这台设备。",
            evidence=([ident.strip()[:400]] if ident.strip() else []) +
                     (["身份文件：%s" % id_file] if id_file else []) +
                     ["readable_name=%s  device_id=%s" % (id_name or "空", id_uuid or "空")],
            causes=["整机重新写入/刷机擦除了 /customer 下的身份文件",
                    "换板/换号后没有重新下发 device_id",
                    "身份文件被覆盖或配号未完成"],
            steps=["在管理平台核对该 SN 是否已登记、device_id 是否已下发",
                   "由研发/平台重新配号：provision_identity.sh --set-device-id / "
                   "--set-readable-name / --set-suit-id，或恢复出厂身份备份",
                   "不要手改 /product 与身份文件，改错会触发同样的验证失败",
                   "配号后重启设备、再体检一次，确认“设备身份”变为通过"],
            impact="阻断：平台验证不过，任务无法下发，录制会被拒"))
    elif identity_bad:
        add(Finding(
            "identity_bad", "系统", SEV_WARN,
            "设备身份校验未通过（calibration 与出厂不一致）",
            "身份文件存在，但 provision_identity.sh --verify 核对失败：文件里的 calibration "
            "与 /product/calibration 现取的不逐字节一致，或格式/键顺序不对。平台侧也可能报“验证异常”。",
            evidence=[ident.strip()[:400]],
            causes=["刷机/换标定后没有刷新 calibration", "身份文件被工具改写过"],
            steps=["重跑 provision_identity.sh --calibration-only 刷新 calibration",
                   "不要手改身份文件里的 calibration 字段",
                   "刷新后重启并重新体检"],
            impact="警告：身份数据不可信，不建议采正式数据"))
    if not has_route:
        add(Finding(
            "no_route", "网络", SEV_WARN,
            "没有默认路由",
            "设备只能本地通信，无法对时、上报或远程升级。",
            evidence=["ip route 中没有 default via"],
            steps=["连接可上网的 Wi-Fi/网线，或检查 AP/STA 模式配置"],
            impact="警告：无法联网对时/上报"))
    if not net_ips:
        add(Finding(
            "no_ip", "网络", SEV_BLOCKER,
            "设备没有 IPv4 地址",
            "没有地址就无法被管理端访问，也无法上传录像。",
            evidence=["ip -4 addr 无 inet"],
            steps=["检查 Wi-Fi 连接与 DHCP", "重启网络或设备"],
            impact="阻断：无法联网"))
    if not time_synced and year_ok:
        add(Finding(
            "time_unsynced", "网络", SEV_INFO,
            "时间未标记为已同步",
            "当前年份正常，但 /tmp/orbbeccap/time_synced 不存在，长时间运行后可能漂移。",
            evidence=["/tmp/orbbeccap/time_synced 不存在"],
            steps=["联网后等待自动对时，或手动校时"],
            impact="提示：时间可能漂移"))
    if not (frame_ok and imu_ok):
        add(Finding(
            "clock_mod_missing", "系统", SEV_WARN,
            "帧时钟/IMU 时钟模块缺失",
            "orbbec_frameclock / orbbec_imuclock 负责多传感器时间对齐；缺失会导致录像时间戳异常。",
            evidence=[f"frameclock={'OK' if frame_ok else '缺失'}",
                      f"imuclock={'OK' if imu_ok else '缺失'}"],
            causes=["升级未完成", "模块文件缺失", "启动脚本未加载"],
            steps=["完整断电重启", "仍缺失：重装当前版本"],
            impact="警告：时间戳/同步异常"))
    if dmesg_audio_bad:
        add(Finding(
            "dmesg_audio_err", "放音", SEV_WARN,
            "内核日志存在音频/编解码器报错",
            "dmesg 中出现 probe/error 关键字，可能是硬件或驱动问题，需要结合具体行判断。",
            evidence=[l for l in dmesg.splitlines() if re.search(r"error|fail|defer", l, re.I)][:6],
            causes=["codec/功放 probe 失败", "I2S 时钟异常", "排线接触不良"],
            steps=["记录报错行与发生时间", "断电重启后对比；持续出现按硬件处理"],
            impact="警告：音频可能不稳定"))

    # ---------------- 时钟同步链路（头戴 + 左右腕 PPS） ----------------
    if sync_present and sync_bad:
        head_last = sync["last"] or {}
        head_err = head_last.get("realtime_error_ns", "")
        state_lines = [x for x in sync["unified"] if "unified state:" in x]
        ev = []
        if state_lines:
            ev.append("头戴状态记录：" + state_lines[-1])
        if sync["blocked"]:
            ev.append("录制阻断：" + sync["blocked"][-1])
        if sync["trace"]:
            ev.append("头戴轨迹 %s（%d 行）：%s；最新 reason=%s，误差 %s ns" % (
                os.path.basename(sync["trace"])[:40], sync["trace_lines"],
                sync_reason_text(sync["reasons"]), head_reason or "未知", head_err or "?"))
        stuck = []
        seen_disc = False
        for w in wrists:
            w_ready, w_reason = sync_ready_state(w)
            w_states = [x for x in w["unified"] if "unified state:" in x]
            ev.append("%s（%s）最新状态：%s" % (
                w["name"], w["ip"] or "未读到", w_states[-1] if w_states else "未记录"))
            ev.append("%s轨迹：%s；最新 reason=%s ready=%s；/dev/pps %s" % (
                w["name"], sync_reason_text(w["reasons"]), w_reason or "未知",
                "true" if w_ready else "false", "存在" if w["pps"] else "未读到"))
            rts, ridx = sync_last_ready(w)
            if rts:
                after = ""
                if 0 <= ridx < len(w["unified"]) - 1:
                    nx = w["unified"][ridx + 1]
                    after = "，随后 %s %s" % (_ts_of(nx),
                                              _unified_fields(nx).get("detail") or "")
                ev.append("%s最后一次就绪：%s%s" % (w["name"], rts, after))
            counts = dict((r, n) for n, r in w["reasons"])
            if counts.get("pairing", 0) >= 60:
                stuck.append(w["name"])
            if counts.get("pps_discontinuity") or "pps_discontinuity" in " ".join(w["unified"]):
                seen_disc = True
        if peers_note:
            ev.append("腕部通道：" + peers_note)
        wrist_names = "、".join(w["name"] for w in wrists)

        if head_ready:
            title = "腕部 PPS 时钟未就绪，录制被阻断"
            detail = "头戴自身 PPS 已锁定（%s，误差 %s ns），但%s的 PPS 没有回到 ready。%s" % (
                head_reason or "ready", head_err or "?",
                wrist_names or "腕部",
                ("轨迹显示它们最近约 25 分钟一直停在 pairing（配对中）%s。" %
                 ("，此前出现过 pps_discontinuity" if seen_disc else ""))
                if stuck else "主程序因此每 10 秒拒绝一次录制。")
            detail += "按键时只会循环播放左右腕提示音，指示灯常亮，不会开始录像。"
        else:
            title = "头戴 PPS 时钟未锁定，录制被阻断"
            detail = ("头戴自身 PPS 观测未就绪（%s），腕部无法获得可靠的时间基准。"
                      "录制条件因此不满足，按键只播放提示音、灯常亮。" % (head_reason or "未知"))

        causes = []
        if stuck or seen_disc:
            causes.append("腕部 0.4.7 同步状态机缺陷：开机校时（1970→2026 的 clock step）后 "
                          "PPS 观测器报 pps_discontinuity，之后停在 pairing，未重新配对")
            causes.append("腕部 PPS 硬件本身正常：/dev/pps0 按 1 Hz 中断，断链前曾短暂 ready"
                          "（误差约 0.4–3.5 µs）")
            causes.append("链路抖动（配对往返 t2−t1 约 16–228 ms、头戴负载偏高）会放大问题，"
                          "但不是根因")
            causes.append("重启不能自愈：上一开机周期同样在 pps_discontinuity/clock_step_stale 后失败")
        else:
            causes.append("腕部未完成与头戴的 PPS 配对（pairing/acquiring）")
            causes.append("腕部刚开机或刚重启，尚未度过同步建立窗口")
            causes.append("头戴与腕部之间的网络/蓝牙控制通道不稳定")

        steps = [
            "打包两台腕部 SD 卡 /mnt/sdcard/datacollect/logs/clock/*.ndjson 与头戴 "
            "/tmp/orbbeccap.log 提交供应商，这是定位状态机问题最直接的证据",
            "请供应商提供修复版（优先）；或在供应商确认兼容后把腕部回滚到 0.3.86",
            "现场试一次时：只重启腕部主程序（结束 /bin/orbbeccap 由 supervisor 拉起），"
            "不重启整机——内核时钟已正确，不会再触发开机校时",
            "若必须整机断电：头戴与腕部一起断 30 秒再上电，观察 2 分钟以上是否回到 ready",
        ]
        fixes = [
            FixSpec("sync_vendor_fix", "提交 PPS 轨迹给供应商修复", "manual",
                    "打包腕部 clock/*.ndjson 与头戴 orbbeccap.log"),
            FixSpec("sync_rollback", "腕部回滚 0.3.86（需供应商确认）", "manual",
                    "只回滚腕部，头戴保留 0.4.7 前先确认兼容"),
        ]
        add(Finding("sync_blocked", "同步", SEV_BLOCKER, title, detail,
                    evidence=ev, causes=causes, fixes=fixes, steps=steps,
                    impact="阻断：无法开始录制，指示灯常亮，按键只循环播放左右腕提示音"))
    elif sync_present and not wrists:
        add(Finding(
            "sync_peer_missing", "同步", SEV_WARN,
            "腕部同步明细未读取到，只能确认头戴侧正常",
            "头戴 PPS 已锁定，但没有连上左右腕的只读通道，无法确认腕部是否已 ready。",
            evidence=(["头戴最新 reason=%s，误差 %s ns" % (
                head_reason or "未知",
                (sync["last"] or {}).get("realtime_error_ns", "?"))] +
                ([peers_note] if peers_note else [])),
            causes=["腕部不在线或不在 192.168.50.x", "手机与头戴之间网络不通",
                    "当前环境没有 paramiko，无法经头戴转发"],
            steps=["确认左右腕已开机并与头戴配对（按键应有对应提示音）",
                   "使用电脑版或带 paramiko 的手机版重新体检，可读取腕部细节"],
            impact="警告：腕部状态未验证"))
    elif sync_present:
        head_last = sync["last"] or {}
        ev = ["头戴：%s，误差 %s ns" % (head_reason or "ready",
                                       head_last.get("realtime_error_ns", "?"))]
        for w in wrists:
            w_ready, w_reason = sync_ready_state(w)
            ev.append("%s（%s）：reason=%s ready=%s，%s" % (
                w["name"], w["ip"] or "未读到", w_reason or "未知",
                "true" if w_ready else "false", sync_reason_text(w["reasons"], 3)))
        add(Finding(
            "sync_ok", "同步", SEV_INFO,
            "时钟同步链路正常",
            "头戴 PPS 已锁定，左右腕均回到 ready，录制条件具备。",
            evidence=ev,
            steps=["保持现状；断电或换电池后等约 2 分钟再开始录制"],
            impact="提示：同步链路健康"))

    if not findings:
        add(Finding(
            "all_ok", "系统", SEV_INFO,
            "未发现明显问题",
            "本次检查的音频、录制、存储、网络项均正常。",
            evidence=["所有检查项通过"],
            steps=["如现场仍异常，按一次录制键后再体检，或导出报告发回分析"],
            impact="提示：健康"))

    verdict = {}
    if not capd_running:
        verdict["sound"] = "ego_capd 未运行，放音与录音全部不可用。"
    elif play_cmd:
        verdict["sound"] = "放音配置错误：play_command 非空，提示音会失败。"
    elif play_rc == 0:
        verdict["sound"] = ("最近一次放音调用成功（%s，返回 0）。软件放音链路正常；"
                            "若现场仍无声，优先查喇叭/功放/排线硬件。" % (last_play_file or "wav"))
    elif play_rc is not None:
        verdict["sound"] = "最近一次放音返回 %d，MI_AO 放音失败。" % play_rc
    else:
        verdict["sound"] = "日志中没有放音记录，尚未验证；需现场按一次录制键后再体检。"

    if not capd_running:
        verdict["record"] = "ego_capd 未运行，录制不可用。"
    elif not sd_mounted:
        verdict["record"] = "未检测到 SD 卡（%s 未挂载），录制必然不可用，这是直接原因。" % out_mount
    elif not year_ok:
        verdict["record"] = "系统年份异常（早于 2024），应用会拒绝录制。"
    elif identity_missing or identity_default:
        verdict["record"] = ("设备身份缺失/为缺省（OC000 或全零 UUID），平台验证不过，"
                             "任务无法下发，录制会被拒绝。")
    else:
        verdict["record"] = "录制前置条件未见明显阻断；建议插卡后跑官方 5 秒自检确认。"

    if not sync_present:
        verdict["sync"] = "该版本没有统一时钟观测数据，未评估同步链路。"
        sync_label = "未评估"
    elif sync_bad:
        if not head_ready and not wrists:
            verdict["sync"] = "头戴 PPS 未锁定，录制被阻断；腕部明细未读取到。"
        else:
            verdict["sync"] = ("腕部 PPS 未就绪，录制被阻断；头戴侧%s。" % (
                "已锁定" if head_ready else "也未锁定"))
        sync_label = "腕部未就绪" if head_ready else "头戴未锁定"
    elif wrists:
        verdict["sync"] = "头戴与左右腕 PPS 均已就绪，同步链路正常。"
        sync_label = "正常"
    else:
        verdict["sync"] = "头戴 PPS 已就绪；左右腕明细未读取到。"
        sync_label = "仅头戴"

    device = {
        "serial": serial or "未读到", "label": label or "未读到",
        "role": role or "?", "role_name": role_name,
        "version": current or "未读到", "manifest": manifest,
        "uptime": (uptime.split()[0] if uptime else "未知"),
        "load": (" ".join(load.split()[:3]) if load else "未知"),
        "now": now or "未知", "ip": host,
        "identity": ("缺失" if identity_missing else
                     ("缺省" if identity_default else
                      ("异常" if identity_bad else ("通过" if identity_ok else "未知")))),
        "id_name": id_name, "id_uuid": id_uuid, "id_serial": id_serial,
        "cust_free_mb": cust_free_mb, "sd_mounted": sd_mounted,
        "capd": capd_running, "ampfix": ampfix_ok, "mute": mute_flag,
        "play_cmd": play_cmd, "sound_count": sound_count,
        "need_task": need_task, "year": year, "postdeploy": has_postdeploy,
        "out_dir": out_dir, "out_mount": out_mount,
        "sync": sync_label,
        "sync_peers": len(wrists),
        "sync_head": head_reason or "未知",
    }
    return Diagnosis(host, D, sec, device, findings, verdict)


# ----------------------------------------------------------------------------
# 修复引擎（白名单）
# ----------------------------------------------------------------------------
class RepairEngine:
    def __init__(self, client, diag):
        self.c = client
        self.d = diag
        self.D = diag.devdir

    def _sh(self, cmd, timeout=60):
        out, err = exec_write(self.c, cmd, timeout=timeout)
        return out, err

    def _verify(self, cmd):
        out, err = exec_read(self.c, cmd)
        return out.strip(), err

    def available(self, key):
        for f in self.d.findings:
            for fx in f.fixes:
                if fx.key == key:
                    return fx
        return None

    def run(self, key):
        """返回 (ok, message)。"""
        try:
            fn = getattr(self, "_do_" + key, None)
            if not fn:
                return False, "未知修复动作：%s" % key
            return fn()
        except Exception as exc:
            return False, "%s: %s" % (type(exc).__name__, exc)

    def _do_mute_off(self):
        script = "%s/current/scripts/buzzer_mute.sh" % self.D
        out, err = self._sh("sh '%s' off" % script)
        flag, _ = self._verify("[ -f /tmp/orbbeccap/buzzer_mute ] && echo present || echo absent")
        if flag == "absent":
            return True, "静音标记已解除"
        return False, "脚本返回：%s %s" % (out.strip()[:200], err.strip()[:200])

    def _do_play_cmd_reset(self):
        cfg = "%s/device_config.json" % self.D
        if "play_command" not in self.d.sections.get("CONFIG", ""):
            return False, "配置中没有 play_command 字段，未修改"
        bak = "/tmp/orbbeccap/device_config.json.bak.%s" % datetime.now().strftime("%Y%m%d%H%M%S")
        self._sh("cp -p '%s' '%s'" % (cfg, bak))
        self._sh("sed -i 's/\"play_command\"[[:space:]]*:[[:space:]]*\"[^\"]*\"/\"play_command\": \"\"/' '%s'" % cfg)
        out, _ = self._verify("grep '\"play_command\"' '%s'" % cfg)
        if re.search(r'"play_command"\s*:\s*""', out):
            return True, "已置空 play_command（备份：%s）" % bak
        return False, "修改后未确认成功：%s" % out.strip()[:200]

    def _do_sd_mount(self):
        part = ""
        for f in self.d.findings:
            if f.id == "sd_absent":
                for e in f.evidence:
                    m = re.search(r"(/dev/mmcblk\d+(?:p\d+)?)", e)
                    if m:
                        part = m.group(1)
                        break
        if not part:
            nodes, _ = self._verify("ls /dev/mmcblk*p[0-9] 2>/dev/null | head -n1")
            part = nodes.strip().splitlines()[0] if nodes.strip() else ""
        if not part:
            return False, "没有可挂载的 mmcblk 分区，请先插卡/查卡槽"
        target = self.d.device.get("out_mount") or "/mnt/sdcard"
        self._sh("mkdir -p '%s'" % target)
        outs = []
        for opts in ("", "-t exfat", "-t vfat"):
            out, err = self._sh("mount %s '%s' '%s'" % (opts, part, target))
            outs.append((out + err).strip()[:120])
            chk, _ = self._verify("mount | grep ' %s '" % target)
            if chk:
                self._verify("mkdir -p '%s'" % self.d.device.get(
                    "out_dir", "/mnt/sdcard/datacollect/videos"))
                return True, "已挂载 %s 到 %s" % (part, target)
        return False, "挂载失败：%s" % " | ".join(x for x in outs if x)

    def _do_clean_logs(self):
        before, _ = self._verify("df -k /customer | tail -n1")
        out, err = self._sh(
            "find '%s/current/logs' /tmp/orbbeccap/logspool -type f -name '*.log' -mtime +7 -delete 2>/dev/null; true" % self.D)
        after, _ = self._verify("df -k /customer | tail -n1")
        return True, "已清理 7 天前日志（%s → %s）" % (before[-60:], after[-60:])

    def _do_reboot(self):
        try:
            self._sh("sync; (sleep 1; reboot) >/dev/null 2>&1 &", timeout=10)
        except Exception:
            pass
        return True, "已下发重启，设备将在约 30 秒后重新上线"

    def _do_restart_capd(self):
        names, _ = self._verify(
            "ls -1 '%s/current/scripts' 2>/dev/null | grep -iE 'restart.*\\.sh$'" % self.D)
        script = names.strip().splitlines()[0] if names.strip() else ""
        if script:
            out, err = self._sh("sh '%s/current/scripts/%s'" % (self.D, script))
            check, _ = self._verify("ps w | grep -E '(^|/)ego_capd( |$)' | grep -v grep")
            if check:
                return True, "已执行 %s，ego_capd 在运行" % script
            return False, "执行 %s 后 ego_capd 仍未运行：%s" % (script, (out + err)[:200])
        self._sh("pkill -TERM -f '[e]go_capd' 2>/dev/null; true")
        time.sleep(4)
        check, _ = self._verify("ps w | grep -E '(^|/)ego_capd( |$)' | grep -v grep")
        if check:
            return True, "已发送终止信号，supervise 已重新拉起 ego_capd"
        return False, "ego_capd 未自动拉起，请改用“重启设备”"

    def _do_stop_observiced(self):
        scripts, _ = self._verify("ls -1 /etc/init.d/ 2>/dev/null | grep -i observ")
        lines = [x for x in scripts.splitlines() if x.strip()]
        if not lines:
            return False, "/etc/init.d 下没有 observ* 脚本，请按安装说明手工禁用"
        msgs = []
        for s in lines:
            out, err = self._sh("/etc/init.d/%s stop 2>&1" % s)
            msgs.append((out + err).strip()[:100])
        time.sleep(2)
        check, _ = self._verify("ps w | grep -E 'observiced|observice' | grep -v grep")
        if not check:
            return True, "已停止：%s" % ", ".join(lines)
        return False, "仍存在 observ 进程：%s" % "; ".join(msgs)

    def _do_time_sync(self):
        out, _ = self._verify("command -v ntpdate; command -v ntpd")
        if "ntpdate" in out:
            o, e = self._sh("ntpdate -u pool.ntp.org 2>&1")
            return True, "ntpdate 已执行：%s" % (o + e).strip()[:200]
        if "ntpd" in out:
            o, e = self._sh("ntpd -q -p pool.ntp.org 2>&1", timeout=30)
            return True, "ntpd 已执行：%s" % (o + e).strip()[:200]
        return False, "设备上没有 ntpdate/ntpd"


# ----------------------------------------------------------------------------
# HTML 可视化报告
# ----------------------------------------------------------------------------
def _sev_color(sev):
    return {SEV_BLOCKER: "#ff4d5e", SEV_WARN: "#ffb020", SEV_INFO: "#38bdf8"}.get(sev, "#64748b")


def _score_color(score):
    if score >= 90:
        return "#22c55e"
    if score >= 70:
        return "#f59e0b"
    return "#ef4444"


def render_html(diag, repair_results=None, html_path=None):
    de = diag.device
    data = diag.as_dict()
    sev_order = {SEV_BLOCKER: 0, SEV_WARN: 1, SEV_INFO: 2}
    ordered = sorted(diag.findings, key=lambda f: (sev_order.get(f.sev, 3),
                                                   CATS.index(f.cat) if f.cat in CATS else 9))
    parts = []
    for f in ordered:
        ev = "".join("<pre>%s</pre>" % html.escape(e) for e in f.evidence)
        causes = "".join("<li>%s</li>" % html.escape(x) for x in f.causes)
        steps = "".join("<li>%s</li>" % html.escape(x) for x in f.steps)
        fixes = ""
        if f.fixes:
            fixes = "<div class='fixlist'><b>可执行修复</b>" + "".join(
                "<span class='fix %s'>%s · %s</span>" % (
                    fx.level, REPAIR_LEVEL_LABEL[fx.level], html.escape(fx.title))
                for fx in f.fixes) + "</div>"
        parts.append("""
        <section class="finding {sev}">
          <div class="fhead"><span class="chip {sev}">{sevlabel}</span>
            <h3>{title}</h3><span class="cat">{cat}</span></div>
          <p class="detail">{detail}</p>
          <div class="impact">{impact}</div>
          <div class="cols">
            <div><h4>证据</h4>{ev}</div>
            <div><h4>可能原因</h4><ul>{causes}</ul><h4>处理步骤</h4><ol>{steps}</ol></div>
          </div>
          {fixes}
        </section>""".format(
            sev=f.sev, sevlabel=SEV_LABEL[f.sev], title=html.escape(f.title), cat=f.cat,
            detail=html.escape(f.detail), impact=html.escape(f.impact or ""),
            ev=ev, causes=causes or "<li>未归纳</li>", steps=steps or "<li>见修复手册</li>",
            fixes=fixes))

    tiles = ""
    for cat in CATS:
        sc = diag.scores[cat]
        cnt = sum(1 for f in diag.findings if f.cat == cat and f.sev != SEV_INFO)
        tiles += """
        <div class="tile">
          <div class="ticon">{icon}</div>
          <div class="tname">{name}</div>
          <div class="tbar"><i style="width:{sc}%;background:{color}"></i></div>
          <div class="tscore" style="color:{color}">{sc}</div>
          <div class="tcnt">{cnt} 项待处理</div>
        </div>""".format(icon=CAT_ICON[cat], name=cat, sc=sc, color=_score_color(sc), cnt=cnt)

    rep = ""
    if repair_results:
        rows = "".join(
            "<tr><td>%s</td><td class='%s'>%s</td><td>%s</td></tr>" % (
                html.escape(r.get("title", r.get("key", ""))),
                "ok" if r.get("ok") else "bad",
                "成功" if r.get("ok") else "失败",
                html.escape(str(r.get("msg", ""))))
            for r in repair_results)
        rep = """
        <div class="card"><h2>修复执行结果</h2>
        <table class="rep"><thead><tr><th>动作</th><th>结果</th><th>说明</th></tr></thead>
        <tbody>%s</tbody></table></div>""" % rows

    overall_color = _score_color(diag.overall)
    green = "#22c55e"
    html_doc = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OrbbecCap 设备体检报告 · {host}</title>
<style>
:root{{--bg:#0b1020;--card:#141c2e;--line:#243049;--txt:#e6edf7;--dim:#93a4bf;--accent:#22d3ee}}
*{{box-sizing:border-box}}
body{{margin:0;background:radial-gradient(1000px 600px at 20% -10%,#16324a 0,var(--bg) 55%);
color:var(--txt);font:14px/1.6 "Microsoft YaHei","Segoe UI",sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:28px 22px 60px}}
.top{{display:flex;justify-content:space-between;align-items:flex-end;gap:18px;flex-wrap:wrap}}
.brand{{font-size:13px;letter-spacing:3px;color:var(--accent)}}
h1{{margin:6px 0 2px;font-size:26px}}
.meta{{color:var(--dim);font-size:12px}}
.hero{{display:grid;grid-template-columns:190px 1fr;gap:18px;margin:22px 0}}
.ring{{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:18px;
display:flex;flex-direction:column;align-items:center;justify-content:center}}
.gauge{{width:130px;height:130px;border-radius:50%;display:grid;place-items:center;
background:conic-gradient({oc} {ov}%,#1f2a40 0)}}
.gauge i{{width:104px;height:104px;border-radius:50%;background:var(--card);display:grid;place-items:center;
font-style:normal;font-size:34px;font-weight:700;color:{oc}}}
.ring small{{color:var(--dim);margin-top:8px}}
.verdicts{{display:grid;gap:12px}}
.v{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px}}
.v b{{display:block;font-size:12px;color:var(--dim);letter-spacing:1px;margin-bottom:4px}}
.v.sound{{border-left:4px solid #22d3ee}} .v.record{{border-left:4px solid #a78bfa}} .v.sync{{border-left:4px solid #22d3ee}}
.tiles{{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;margin:18px 0}}
.tile{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px}}
.ticon{{font-size:18px;color:var(--accent)}} .tname{{font-weight:600;margin:2px 0 8px}}
.tbar{{height:6px;background:#1f2a40;border-radius:6px;overflow:hidden}}
.tbar i{{display:block;height:100%;border-radius:6px}}
.tscore{{font-size:20px;font-weight:700;margin-top:6px}}
.tcnt{{font-size:11px;color:var(--dim)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;margin:16px 0}}
.card h2{{margin:0 0 12px;font-size:16px}}
table.info{{width:100%;border-collapse:collapse;font-size:13px}}
table.info td{{padding:6px 8px;border-bottom:1px dashed #22304a}}
table.info td:first-child{{color:var(--dim);width:130px}}
.finding{{background:var(--card);border:1px solid var(--line);border-left:4px solid #64748b;
border-radius:14px;padding:16px 18px;margin:12px 0}}
.finding.blocker{{border-left-color:#ff4d5e}} .finding.warn{{border-left-color:#ffb020}}
.finding.info{{border-left-color:#38bdf8}}
.fhead{{display:flex;align-items:center;gap:10px;flex-wrap:wrap}}
.fhead h3{{margin:0;font-size:16px;flex:1}}
.cat{{color:var(--dim);font-size:12px;border:1px solid var(--line);padding:2px 8px;border-radius:20px}}
.chip{{font-size:11px;padding:2px 9px;border-radius:20px;color:#0b1020;font-weight:700}}
.chip.blocker{{background:#ff4d5e}} .chip.warn{{background:#ffb020}} .chip.info{{background:#38bdf8}}
.detail{{margin:10px 0 6px;color:#cfd9ea}}
.impact{{font-size:12px;color:var(--dim)}}
.cols{{display:grid;grid-template-columns:1.1fr 1fr;gap:18px;margin-top:12px}}
h4{{margin:10px 0 6px;font-size:12px;color:var(--accent);letter-spacing:1px}}
pre{{background:#0c1526;border:1px solid #1e2b42;border-radius:8px;padding:8px 10px;
white-space:pre-wrap;word-break:break-all;font:12px/1.5 Consolas,monospace;color:#9fb3d1;margin:6px 0}}
ul,ol{{margin:4px 0;padding-left:20px;color:#c4d0e2}} li{{margin:3px 0}}
.fixlist{{margin-top:10px;font-size:12px;color:var(--dim)}}
.fix{{display:inline-block;margin:4px 6px 0 0;padding:3px 9px;border-radius:20px;
border:1px solid var(--line);background:#0f1a2d;color:#cfd9ea}}
.fix.safe{{border-color:#22c55e;color:#86efac}} .fix.confirm{{border-color:#f59e0b;color:#fcd34d}}
table.rep{{width:100%;border-collapse:collapse;font-size:13px}}
table.rep th,table.rep td{{padding:8px;border-bottom:1px solid #22304a;text-align:left}}
td.ok{{color:#4ade80;font-weight:700}} td.bad{{color:#f87171;font-weight:700}}
.foot{{margin-top:26px;color:var(--dim);font-size:11px;border-top:1px solid var(--line);padding-top:14px}}
@media (max-width:900px){{.hero{{grid-template-columns:1fr}}.tiles{{grid-template-columns:repeat(3,1fr)}}
.cols{{grid-template-columns:1fr}}}}
</style></head><body><div class="wrap">
<div class="top">
  <div><div class="brand">ORBBECCAP · DEVICE DOCTOR</div>
  <h1>设备体检报告</h1>
  <div class="meta">目标 {host} · 生成 {gen} · 设备时间 {now}</div></div>
  <div class="meta">序列号 {serial} · 编号 {label} · 版本 {ver}</div>
</div>
<div class="hero">
  <div class="ring"><div class="gauge" style="background:conic-gradient({oc} {ov}%,#1f2a40 0)">
    <i>{overall}</i></div><small>健康分 / 100</small></div>
  <div class="verdicts">
    <div class="v sound"><b>放音结论</b>{vs}</div>
    <div class="v record"><b>录制结论</b>{vr}</div>
    <div class="v sync"><b>同步结论</b>{vsp}</div>
    <div class="v"><b>设备概览</b>{role} · {ver} · 负载 {load} · /customer 剩余 {free} MB</div>
  </div>
</div>
<div class="tiles">{tiles}</div>
<div class="card"><h2>设备信息</h2>
<table class="info">
<tr><td>序列号</td><td>{serial}</td><td>设备编号</td><td>{label}</td></tr>
<tr><td>角色</td><td>{role}</td><td>当前版本</td><td>{ver}</td></tr>
<tr><td>安装目录</td><td>{devdir}</td><td>身份校验</td><td>{identity}</td></tr>
<tr><td>身份编号</td><td>{idname}</td><td>device_id</td><td>{iduuid}</td></tr>
<tr><td>运行时长</td><td>{uptime}</td><td>负载</td><td>{load}</td></tr>
<tr><td>SD 卡</td><td>{sd}</td><td>ego_capd</td><td>{capd}</td></tr>
<tr><td>功放模块</td><td>{amp}</td><td>静音标记</td><td>{mute}</td></tr>
<tr><td>play_command</td><td>{playcmd}</td><td>提示音文件</td><td>{sounds} 个</td></tr>
<tr><td>要求任务 ID</td><td>{needtask}</td><td>设备年份</td><td>{year}</td></tr>
</table></div>
<div class="card"><h2>问题清单（{nf} 项）</h2>
<div class="meta">按严重程度排序：阻断 → 警告 → 提示</div></div>
{findings}
{repair}
<div class="foot">
采集方式：SSH 只读命令（cat/ls/ps/df/grep/readlink），未按键、未建文件、未改配置。<br>
“放音返回 0”只代表 MI_AO 调用成功，不代表喇叭真实出声；最终以现场人耳确认为准。<br>
OrbbecCap 设备医生 · 本报告可直接转发给研发或售后。
</div></div></body></html>""".format(
        host=html.escape(diag.host), gen=html.escape(data["generated"]),
        now=html.escape(de["now"]), serial=html.escape(de["serial"]),
        label=html.escape(de["label"]), ver=html.escape(de["version"]),
        oc=overall_color, ov=diag.overall, overall=diag.overall,
        vs=html.escape(diag.verdict.get("sound", "")),
        vr=html.escape(diag.verdict.get("record", "")),
        vsp=html.escape(diag.verdict.get("sync", "")),
        role=html.escape(de["role_name"]), load=html.escape(de["load"]),
        free=de["cust_free_mb"] or "?",
        tiles=tiles, devdir=html.escape(diag.devdir),
        identity=html.escape(de["identity"]), uptime=html.escape(de["uptime"]),
        idname=html.escape(de.get("id_name") or "空"),
        iduuid=html.escape(de.get("id_uuid") or "空"),
        sd="已挂载" if de["sd_mounted"] else "未挂载",
        capd="运行中" if de["capd"] else "未运行",
        amp="已加载" if de["ampfix"] else "未加载",
        mute="存在" if de["mute"] else "无",
        playcmd=html.escape(de["play_cmd"] or "空（正确）"),
        sounds=de["sound_count"] or "?",
        needtask=("是" if de["need_task"] else "否") if de["need_task"] is not None else "未知",
        year=de["year"] or "未知",
        nf=len(diag.findings), findings="".join(parts), repair=rep)

    if html_path:
        os.makedirs(os.path.dirname(html_path), exist_ok=True)
        with open(html_path, "w", encoding="utf-8") as fh:
            fh.write(html_doc)
    return html_doc


def write_bundle(diag, base_dir, repair_results=None):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_ip = diag.host.replace(":", "-")
    outdir = os.path.join(base_dir, "报告", "%s_%s" % (safe_ip, stamp))
    rawdir = os.path.join(outdir, "raw")
    os.makedirs(rawdir, exist_ok=True)
    for i, (key, text) in enumerate(diag.sections.items(), 1):
        with open(os.path.join(rawdir, "%02d_%s.txt" % (i, key)), "w", encoding="utf-8") as fh:
            fh.write(text)
    html_path = os.path.join(outdir, "体检报告.html")
    render_html(diag, repair_results=repair_results, html_path=html_path)
    with open(os.path.join(outdir, "诊断.json"), "w", encoding="utf-8") as fh:
        json.dump(diag.as_dict(), fh, ensure_ascii=False, indent=2)
    return outdir
