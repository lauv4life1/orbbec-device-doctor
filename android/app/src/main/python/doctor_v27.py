"""CyberOrigin 设备医生 v2.7 后端扩展模块。

能力清单：
- #01/#02/#04/#06: 六目头戴 (CyberCap2 RK3576) & 六目腕表 (CyberWrist RV1106) 完整体检、硬件遥测与白名单修复；
  双目设备同步补充温度/电量/Wi-Fi RSSI/摄像头节点只读遥测。
- #03: 离线手机授时（支持无外网 AP 直连环境下将手机 UTC 时间写入设备并同步 RTC，且 NTP 失败自动回退）。
- #05: 升级前设备电量预检（低电量且未充电时返回预警）。
- #22: 审计日志增强（升级记录入库 + GET /api/audit 返回结构化 entries）。
- #23: 局域网协同浏览器上传自定义升级包 / YOLO 模型（POST /api/upgrade/upload）。
- #25/#26: 相机代理 SSRF 防护（拦截 loopback 与公网目标）、局域网本地路径隔离、PIN 输错限流与 30 分钟空闲自动关闭。
"""
import datetime
import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.parse

import doctor_core
import server
import ssh_common
import upgrade

_INSTALLED = False

# ---------- 常量 ----------
SIX_CORE_SERVICES = (
    "cybercap-hardware-interface",
    "cybercap-video-recording",
    "cybercap-health-monitor",
    "cybercap-update-manager",
)
SIX_AUX_SERVICES = (
    "cybercap-ap",
    "cybercap-apsta",
    "cybercap-timesync",
    "cybercap-npu-freq",
    "cybercap-usb-export",
    "cybercap-ota-confirm",
)
SIX_CAM_LINKS = (
    ("/dev/video_front", "前视相机 (USB3 2-1)"),
    ("/dev/video_down", "下视相机 (Hub 1-1.4.1)"),
    ("/dev/video_side", "侧视相机 (Hub 1-1.4.3)"),
)
SIX_MIN_YEAR = 2026
ZERO_UUID = "00000000-0000-0000-0000-000000000000"
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

HW_TELEMETRY_CMD = (
    "echo '@@TEMP';"
    "for z in /sys/class/thermal/thermal_zone*; do "
    "  [ -r \"$z/temp\" ] && printf '%s=%s\\n' \"$(cat \"$z/type\" 2>/dev/null || basename \"$z\")\" \"$(cat \"$z/temp\" 2>/dev/null)\"; "
    "done;"
    "echo '@@BAT';"
    "for p in /sys/class/power_supply/*; do "
    "  [ -r \"$p/capacity\" ] && printf '%s cap=%s status=%s\\n' \"$(basename \"$p\")\" \"$(cat \"$p/capacity\" 2>/dev/null)\" \"$(cat \"$p/status\" 2>/dev/null)\"; "
    "done;"
    "echo '@@WIFI';"
    "iw dev 2>/dev/null | grep -E 'Interface|ssid|txpower' | head -n 12;"
    "for iface in $(ls /sys/class/net 2>/dev/null | grep -E '^wl'); do "
    "  echo \"iface=$iface\"; iw dev \"$iface\" link 2>/dev/null | grep -E 'SSID|signal|tx bitrate' | head -n 6; "
    "done;"
    "cat /proc/net/wireless 2>/dev/null | tail -n +3;"
    "echo '@@NPU';"
    "for f in /sys/class/devfreq/*npu*/cur_freq /sys/class/devfreq/*rknpu*/cur_freq; do "
    "  [ -r \"$f\" ] && echo \"npu_freq=$(cat \"$f\" 2>/dev/null)\"; "
    "done;"
    "echo '@@VIDEO';"
    "ls -l /dev/video* 2>/dev/null | head -n 20;"
    "echo '@@END'"
)

# ---------- 工具函数 ----------

def _parse_hw_telemetry(raw):
    """解析 HW_TELEMETRY_CMD 输出为结构化遥测字典。"""
    out = {
        "temp_c": None,
        "temp_detail": "",
        "battery_pct": None,
        "battery_status": "",
        "wifi_rssi": None,
        "npu_mhz": None,
        "video_nodes": [],
    }
    if not raw:
        return out
    sections = {}
    cur = None
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith("@@"):
            cur = s[2:]
            sections[cur] = []
        elif cur is not None:
            sections[cur].append(s)

    # 温度（取最高区温度）
    temps = []
    for ln in sections.get("TEMP", []):
        if "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        try:
            fv = float(v.strip())
            c = fv / 1000.0 if fv > 200 else fv
            if -20.0 <= c <= 140.0:
                temps.append((round(c, 1), k.strip()))
        except Exception:
            pass
    if temps:
        temps.sort(reverse=True)
        out["temp_c"] = temps[0][0]
        out["temp_detail"] = ", ".join(f"{name}:{val}°C" for val, name in temps[:3])

    # 电池
    for ln in sections.get("BAT", []):
        m_cap = re.search(r"cap=(\d+)", ln)
        m_st = re.search(r"status=(.+)$", ln)
        if m_cap:
            pct = int(m_cap.group(1))
            if 0 <= pct <= 100:
                out["battery_pct"] = pct
                out["battery_status"] = m_st.group(1).strip() if m_st else ""
                break

    # Wi-Fi RSSI
    for ln in sections.get("WIFI", []):
        m = re.search(r"signal:\s*(-?\d+)\s*dBm", ln, re.I)
        if m:
            out["wifi_rssi"] = int(m.group(1))
            break
    if out["wifi_rssi"] is None:
        for ln in sections.get("WIFI", []):
            # /proc/net/wireless: wlan0: 0000   70.  -40.  -256
            m = re.match(r"^\w+:\s+\d+\s+[\d.]+\s+(-?\d+)\.", ln)
            if m:
                val = int(m.group(1))
                if -120 <= val <= -1:
                    out["wifi_rssi"] = val
                    break

    # NPU 频率
    for ln in sections.get("NPU", []):
        m = re.search(r"npu_freq=(\d+)", ln)
        if m:
            hz = int(m.group(1))
            out["npu_mhz"] = round(hz / 1_000_000) if hz > 10_000 else hz
            break

    # Video 节点
    for ln in sections.get("VIDEO", []):
        m = re.search(r"(/dev/video\S+)", ln)
        if m:
            out["video_nodes"].append(m.group(1))
    return out


def _read_str(c, cmd, timeout=15):
    res = doctor_core.exec_read(c, cmd, timeout=timeout)
    if isinstance(res, tuple):
        if len(res) >= 3 and isinstance(res[0], int):
            out = str(res[1] or "")
            err = str(res[2] or "")
        else:
            out = str(res[0] or "")
            err = str(res[1] or "") if len(res) > 1 else ""
        return out if out.strip() else err
    return str(res or "")


def _sh_str(self, cmd, timeout=25):
    res = self._sh(cmd, timeout=timeout)
    if isinstance(res, tuple):
        if len(res) >= 3 and isinstance(res[0], int):
            out = str(res[1] or "").strip()
            err = str(res[2] or "").strip()
        else:
            out = str(res[0] or "").strip()
            err = str(res[1] or "").strip() if len(res) > 1 else ""
        return (out + ("\n" + err if err else "")).strip()
    return str(res or "").strip()


def _detect_family(c):
    """只读判断当前 SSH 设备家族：cybercap2 / cyberwrist / orbbec。"""
    probe = (
        "compat=$(tr '\\0' ' ' </proc/device-tree/compatible 2>/dev/null || true);"
        "echo \"COMPAT=$compat\";"
        "[ -f /var/lib/cyber-cap/ota/installed_version ] && echo HAS_CC_VER=1;"
        "[ -f /etc/cyber-cap/device_id.json ] && echo HAS_CC_ID=1;"
        "[ -d /root/cyberwrist ] && echo HAS_CW_DIR=1;"
        "[ -f /etc/init.d/S99cyberwrist ] && echo HAS_CW_INIT=1;"
        "[ -d /customer/orbbeccap ] && echo HAS_OB_DIR=1;"
        "[ -d /customer/cyber-cap ] && echo HAS_CUST_CC=1;"
        "systemctl list-unit-files 'cybercap-*' 2>/dev/null | head -n 3"
    )
    out = _read_str(c, probe, timeout=10)
    low = out.lower()
    if "has_cc_ver=1" in low or "has_cc_id=1" in low or "cybercap-video-recording" in low or "rk3576" in low:
        return "cybercap2"
    if "has_cw_dir=1" in low or "has_cw_init=1" in low or "rv1106" in low:
        return "cyberwrist"
    return "orbbec"


def _parse_id_json(raw):
    if not raw:
        return {}
    s = raw.strip()
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        try:
            obj = json.loads(s[i : j + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _norm_sn(s):
    """规范化序列号：去非字母数字、转大写，并对纯数字/十六进制序列号兼容前导零差异（如 00123 与 123）。"""
    clean = re.sub(r"[^A-Za-z0-9]", "", str(s or "")).upper()
    if clean and re.fullmatch(r"[0-9A-F]+", clean):
        return clean.lstrip("0") or "0"
    return clean


def _is_placeholder_name(name):
    """仅当编号为空或全零占位（如 OC000/CC000/OWL000/CWL000/000）时返回 True；允许 OC001、0012 等合法前导零编号。"""
    n = str(name or "").strip()
    if not n:
        return True
    if re.fullmatch(r"0+", n):
        return True
    if re.fullmatch(r"(?:OC|CC|CW[LR]|OW[LR])0+", n, re.I):
        return True
    return False


def _finding_id(f):
    """兼容 doctor_core.Finding（属性名为 id）与自定义对象。"""
    return getattr(f, "id", None) or getattr(f, "fid", None) or ""


def _parse_df_avail_mb(df_text):
    """从 df -m 输出取可用空间 MB（整数）。"""
    for ln in (df_text or "").splitlines():
        parts = ln.split()
        if len(parts) >= 4 and parts[0] != "Filesystem" and parts[3].isdigit():
            return int(parts[3])
    return None


def _parse_uptime_str(sys_text):
    m = re.search(r"uptime:\s*([0-9.]+)", sys_text or "")
    if not m:
        return "未知"
    sec = int(float(m.group(1)))
    h, rem = divmod(sec, 3600)
    mins = rem // 60
    return f"{h}h {mins}m" if h else f"{mins}m {sec % 60}s"


def _parse_load_str(sys_text):
    m = re.search(r"loadavg:\s*([0-9.]+\s+[0-9.]+\s+[0-9.]+)", sys_text or "")
    return m.group(1) if m else "未知"


def _parse_date_info(sys_text):
    m_iso = re.search(r"dateiso:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", sys_text or "")
    now_str = m_iso.group(1) if m_iso else ""
    year = int(now_str[:4]) if now_str and now_str[:4].isdigit() else 0
    return now_str, year


def _check_identity_common(findings, id_obj, hw_serial, expected_prefixes, id_path_hint):
    """通用身份校验（返回 identity_status, id_name, id_uuid, id_serial）。"""
    Finding = doctor_core.Finding
    id_name = str(id_obj.get("readable_name") or "").strip()
    id_uuid = str(id_obj.get("device_id") or "").strip()
    suit_id = str(id_obj.get("suit_id") or "").strip()
    id_serial = str(id_obj.get("serial_id") or "").strip()

    if not id_obj:
        findings.append(
            Finding(
                "identity_missing",
                "系统",
                "blocker",
                "缺少设备身份文件",
                f"未读取到有效的 {id_path_hint}，平台任务下发与录制会被拒绝。",
                evidence=[f"期望路径：{id_path_hint}"],
                causes=["设备尚未完成烧号/配号", "身份文件被损坏或权限异常"],
                steps=["使用配号工具写入合法的 readable_name / device_id / serial_id"],
                impact="阻断：无法通过平台鉴权或开始录制",
            )
        )
        return "缺失", "", "", ""

    bad_reasons = []
    if _is_placeholder_name(id_name):
        bad_reasons.append(f"编号为缺省/空值（{id_name or '空'}）")
    elif expected_prefixes and not any(id_name.upper().startswith(p) for p in expected_prefixes):
        # 兼容纯数字或带前导零的编号，仅在明确是其他角色前缀时告警
        if re.match(r"^(OC|CC|CW[LR]|OW[LR])", id_name, re.I):
            bad_reasons.append(f"编号前缀异常（{id_name}，期望 {'/'.join(expected_prefixes)}）")

    if not id_uuid or id_uuid == ZERO_UUID or not UUID_RE.match(id_uuid):
        bad_reasons.append(f"device_id 非法或全零（{id_uuid or '空'}）")
    if suit_id and (suit_id == ZERO_UUID or not UUID_RE.match(suit_id)):
        bad_reasons.append(f"suit_id 非法或全零（{suit_id}）")
    if hw_serial and id_serial and _norm_sn(hw_serial) != _norm_sn(id_serial):
        bad_reasons.append(f"身份序列号（{id_serial}）与硬件序列号（{hw_serial}）不一致")

    if bad_reasons:
        findings.append(
            Finding(
                "identity_bad",
                "系统",
                "blocker",
                "设备身份核验异常",
                "；".join(bad_reasons) + "。",
                evidence=[json.dumps(id_obj, ensure_ascii=False)[:400]],
                causes=["出厂配号未完成或误拷贝了其他机器的 device_id.json"],
                steps=["核对机身 SN 后重新写入正确的设备身份文件"],
                impact="阻断：平台校验不通过，录制可能被拒",
            )
        )
        return "异常", id_name, id_uuid, id_serial

    return "通过", id_name, id_uuid, id_serial


def _append_hw_findings(findings, hw):
    """把温度 / 电量 / Wi-Fi RSSI 告警统一并入 findings。"""
    Finding = doctor_core.Finding
    if hw.get("temp_c") is not None and hw["temp_c"] >= 80.0:
        sev = "blocker" if hw["temp_c"] >= 90.0 else "warn"
        findings.append(
            Finding(
                "thermal_high",
                "系统",
                sev,
                f"设备温度偏高（{hw['temp_c']}°C）",
                f"检测到 SoC 热区温度达到 {hw['temp_c']}°C（{hw.get('temp_detail') or ''}），高温可能触发降频或录制掉帧。",
                evidence=[hw.get("temp_detail") or f"max={hw['temp_c']}°C"],
                causes=["散热风道受阻或风扇停转", "高负载连续录制/推理环境温度偏高"],
                steps=["检查设备散热孔与风扇状态", "暂停录制降温后再继续作业"],
                impact="警告：可能触发 CPU/NPU 降频或录制丢帧",
            )
        )
    if hw.get("battery_pct") is not None:
        charging = str(hw.get("battery_status") or "").lower() in ("charging", "full")
        if hw["battery_pct"] <= 15 and not charging:
            findings.append(
                Finding(
                    "battery_low",
                    "系统",
                    "warn",
                    f"设备电量偏低（{hw['battery_pct']}%）",
                    f"当前电量 {hw['battery_pct']}%（{hw.get('battery_status') or '未充电'}），录制或刷机过程中存在中途断电风险。",
                    evidence=[f"battery={hw['battery_pct']}% status={hw.get('battery_status')}"],
                    causes=["电池未充满或外接电源未插牢"],
                    steps=["建议先接通电源或更换满电电池再进行录制/升级"],
                    impact="警告：随时可能低电关机",
                )
            )
    if hw.get("wifi_rssi") is not None and hw["wifi_rssi"] <= -78:
        findings.append(
            Finding(
                "wifi_weak",
                "网络",
                "warn",
                f"Wi-Fi 信号偏弱（{hw['wifi_rssi']} dBm）",
                f"当前无线信号强度仅 {hw['wifi_rssi']} dBm，可能导致镜头预览卡顿、腕部断连或固件传输变慢。",
                evidence=[f"rssi={hw['wifi_rssi']} dBm"],
                causes=["距离路由器/热点过远或天线接触不良"],
                steps=["靠近热点/路由器或改用设备 AP 直连模式"],
                impact="警告：网络吞吐下降，传输与同步易波动",
            )
        )


# ---------- 六目头戴采集与诊断 ----------

def _collect_six_head(c, on_log=None):
    def log(m):
        if on_log:
            try:
                on_log(m)
            except Exception:
                pass

    log("识别到六目头戴（CyberCap2），开始只读体检采集...")
    sec = {"_V27_FAMILY": "cybercap2"}
    cmds = [
        ("SYS", "uname -a; echo uptime: $(cat /proc/uptime 2>/dev/null); echo loadavg: $(cat /proc/loadavg 2>/dev/null); echo dateiso: $(date '+%Y-%m-%d %H:%M:%S')"),
        ("PRODUCT", "echo serial: $(cat /product/serial_number 2>/dev/null); echo cpu_sn: $(awk -F: '/Serial/{gsub(/ /,\"\",$2);print $2;exit}' /proc/cpuinfo 2>/dev/null)"),
        ("IDJSON", "for f in /etc/cyber-cap/device_id.json /customer/cyber-cap/device_id.json; do [ -f \"$f\" ] && { echo \"PATH=$f\"; cat \"$f\"; break; }; done"),
        ("VERSION", "echo installed: $(cat /var/lib/cyber-cap/ota/installed_version 2>/dev/null); for m in /opt/cyber-cap/manifest.json /usr/local/share/cyber-cap/manifest.json /customer/cyber-cap/manifest.json; do [ -f \"$m\" ] && { grep -m1 '\"version\"' \"$m\"; break; }; done"),
        ("SERVICES", "for s in " + " ".join(SIX_CORE_SERVICES + SIX_AUX_SERVICES) + "; do printf '%s=%s\\n' \"$s\" \"$(systemctl is-active \"$s\" 2>/dev/null || echo inactive)\"; done"),
        ("CAMERAS", "for d in /dev/video_front /dev/video_down /dev/video_side; do [ -e \"$d\" ] && printf '%s=OK(%s)\\n' \"$d\" \"$(readlink -f \"$d\" 2>/dev/null)\" || printf '%s=MISSING\\n' \"$d\"; done; echo '---'; lsusb -t 2>/dev/null | head -n 30"),
        ("YOLO", "MODEL=/var/lib/cyber-cap/ml_models/hand_yolo.rknn; [ -f \"$MODEL\" ] && { echo \"exists=yes\"; ls -l \"$MODEL\"; sha256sum \"$MODEL\" 2>/dev/null; } || echo \"exists=no\"; echo '---'; echo \"expected=$(cat /etc/cyber-cap/hand-model.sha256 2>/dev/null | awk '{print $1}')\""),
        ("STORAGE", "mount 2>/dev/null | grep -E ' /data |mmcblk1' || true; echo '---'; df -m /data 2>&1; echo '---'; df -m / 2>&1; echo '---'; ls -ld /data /data/datacollect /data/datacollect/videos 2>&1; echo '---'; ls -l /dev/mmcblk* 2>&1"),
        ("RECSTATE", "echo active_flag=$([ -e /run/cyber-cap/recording.active ] && echo yes || echo no); cat /run/cyber-cap/recording.state 2>/dev/null | head -c 500"),
        ("TIME", "echo time_synced=$([ -f /run/cyber-cap/time_synced ] && echo present || echo absent); echo clock_sync=$([ -x /usr/local/bin/clock_sync ] && echo present || echo absent); echo postdeploy=$([ -x /usr/local/bin/postdeploy_check.sh ] && echo present || echo absent)"),
        ("AUDIO", "cat /proc/asound/cards 2>&1 | head -n 10"),
        ("NET", "ip -4 -o addr show 2>&1; echo '---'; ip route 2>&1 | head -n 10"),
        ("HW_V27", HW_TELEMETRY_CMD),
    ]
    for key, cmd in cmds:
        sec[key] = _read_str(c, cmd, timeout=15)
    log("六目头戴只读采集完成，正在生成诊断结论...")
    return "/etc/cyber-cap", sec


def _diagnose_six_head(host, D, sec):
    Finding = doctor_core.Finding
    FixSpec = doctor_core.FixSpec
    Diagnosis = doctor_core.Diagnosis

    findings = []
    sys_txt = sec.get("SYS", "")
    now_str, year = _parse_date_info(sys_txt)
    uptime = _parse_uptime_str(sys_txt)
    load = _parse_load_str(sys_txt)

    # 硬件序列号 & 身份
    prod = sec.get("PRODUCT", "")
    m_sn = re.search(r"serial:\s*(\S+)", prod)
    m_cpu = re.search(r"cpu_sn:\s*(\S+)", prod)
    hw_serial = (m_sn.group(1) if m_sn else "") or (m_cpu.group(1) if m_cpu else "")
    id_obj = _parse_id_json(sec.get("IDJSON", ""))
    identity_status, id_name, id_uuid, id_serial = _check_identity_common(
        findings, id_obj, hw_serial, ("CC",), "/etc/cyber-cap/device_id.json"
    )

    # 版本
    ver_txt = sec.get("VERSION", "")
    m_ver = re.search(r"installed:\s*v?([0-9]+\.[0-9]+(?:\.[0-9]+)*)", ver_txt)
    if not m_ver:
        m_ver = re.search(r'"version"\s*:\s*"v?([^"]+)"', ver_txt)
    version = m_ver.group(1) if m_ver else "未知"

    # 服务检查
    svc_map = {}
    for ln in (sec.get("SERVICES", "")).splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            svc_map[k.strip()] = v.strip()
    down_core = [s for s in SIX_CORE_SERVICES if svc_map.get(s) != "active"]
    up_core = [s for s in SIX_CORE_SERVICES if svc_map.get(s) == "active"]
    if down_core:
        findings.append(
            Finding(
                "six_services_down",
                "录制",
                "blocker",
                f"六目核心服务未运行（{len(down_core)}/{len(SIX_CORE_SERVICES)}）",
                f"以下核心服务未处于 active 状态：{', '.join(down_core)}。",
                evidence=[f"{k}={svc_map.get(k, 'unknown')}" for k in SIX_CORE_SERVICES],
                causes=["服务崩溃或升级后未正常拉起", "依赖设备/配置文件缺失导致启动失败"],
                fixes=[
                    FixSpec("six_restart_services", "重启六目核心服务", "confirm", "依次重启异常的 cybercap-* 核心 systemd 服务并验证状态"),
                    FixSpec("reboot", "重启设备", "confirm", "sync 后重启六目头戴"),
                ],
                steps=["先尝试一键重启六目核心服务；如仍失败则检查 journalctl 日志或重刷六目固件"],
                impact="阻断：六目采集/健康监控/录制不可用",
            )
        )

    # 三路 USB 相机检查
    cam_txt = sec.get("CAMERAS", "")
    missing_cams = []
    ok_cams = []
    for dev_path, label in SIX_CAM_LINKS:
        if f"{dev_path}=OK(" in cam_txt:
            ok_cams.append(label.split(" ")[0])
        else:
            missing_cams.append(f"{label}（{dev_path}）")
    if missing_cams:
        findings.append(
            Finding(
                "six_cameras_missing",
                "录制",
                "blocker",
                f"六目 USB 相机缺失（{len(missing_cams)}/3 路）",
                f"未检测到固定 udev 相机节点：{'、'.join(missing_cams)}。",
                evidence=[ln for ln in cam_txt.splitlines()[:12] if ln.strip()],
                causes=["相机 USB 线松动或插错 USB Hub 端口（规则按物理口绑定）", "udev 规则未触发或相机模组供电不足"],
                fixes=[FixSpec("six_udev_reload", "重载相机 udev 规则", "safe", "执行 udevadm reload-rules & trigger 重新绑定三路相机节点")],
                steps=["先尝试重载 udev 规则；若仍缺失请核对前视 2-1、下视 1-1.4.1、侧视 1-1.4.3 接线"],
                impact="阻断：相机流缺失，无法完成六目同步录制",
            )
        )

    # YOLO RKNN 模型检查
    yolo_txt = sec.get("YOLO", "")
    yolo_exists = "exists=yes" in yolo_txt
    m_actual_sha = re.search(r"([0-9a-fA-F]{64})\s+/var/lib/cyber-cap/ml_models/hand_yolo\.rknn", yolo_txt)
    m_exp_sha = re.search(r"expected=([0-9a-fA-F]{64})", yolo_txt)
    actual_sha = m_actual_sha.group(1).lower() if m_actual_sha else ""
    exp_sha = m_exp_sha.group(1).lower() if m_exp_sha else ""
    yolo_status = "正常"
    if not yolo_exists:
        yolo_status = "缺失"
        findings.append(
            Finding(
                "six_yolo_missing",
                "系统",
                "blocker",
                "缺少 YOLO 手部检测模型（hand_yolo.rknn）",
                "未在 /var/lib/cyber-cap/ml_models/hand_yolo.rknn 找到模型文件，手部检测推理服务无法工作。",
                evidence=[yolo_txt[:300]],
                causes=["新机尚未部署 RKNN 模型", "模型文件被误删"],
                steps=["切到「升级与模型 → YOLO 模型」一键部署内置 hand_yolo_640x416.rknn"],
                impact="阻断：NPU 手部检测不可用",
            )
        )
    elif exp_sha and actual_sha and actual_sha != exp_sha:
        yolo_status = "校验不一致"
        findings.append(
            Finding(
                "six_yolo_mismatch",
                "系统",
                "warn",
                "YOLO 模型 SHA-256 与校验文件不一致",
                f"当前模型 {actual_sha[:12]}… 与 /etc/cyber-cap/hand-model.sha256（{exp_sha[:12]}…）不一致。",
                evidence=[f"actual={actual_sha}", f"expected={exp_sha}"],
                causes=["模型文件损坏或未通过标准流程更新"],
                steps=["切到「升级与模型 → YOLO 模型」重新部署并校验"],
                impact="警告：推理行为可能与当前固件版本不匹配",
            )
        )
    else:
        yolo_status = f"正常 ({actual_sha[:8]}…)" if actual_sha else "正常"

    # 存储 /data 与根分区
    st_parts = sec.get("STORAGE", "").split("---")
    mount_part = st_parts[0] if len(st_parts) > 0 else ""
    df_data_part = st_parts[1] if len(st_parts) > 1 else ""
    df_root_part = st_parts[2] if len(st_parts) > 2 else ""
    data_mounted = "/data" in mount_part
    data_free_mb = _parse_df_avail_mb(df_data_part) if data_mounted else None
    root_free_mb = _parse_df_avail_mb(df_root_part)

    if not data_mounted:
        findings.append(
            Finding(
                "six_data_unmounted",
                "存储",
                "blocker",
                "数据存储卡（/data）未挂载",
                "未检测到 /data（/dev/mmcblk1）挂载，六目视频录制无法落盘。",
                evidence=[mount_part.strip() or "(无 /data 挂载记录)"],
                causes=["未插 TF/SD 卡或卡槽接触不良", "文件系统异常未能自动挂载"],
                fixes=[FixSpec("six_mount_data", "尝试挂载 /data 存储卡", "safe", "检测 /dev/mmcblk1* 并尝试挂载到 /data")],
                steps=["确认存储卡已插紧后点击尝试挂载，或检查存储卡格式"],
                impact="阻断：录制必然失败",
            )
        )
    elif data_free_mb is not None and data_free_mb < 2048:
        findings.append(
            Finding(
                "six_data_low",
                "存储",
                "warn",
                f"/data 剩余空间偏低（{data_free_mb} MB）",
                f"存储卡可用空间不足 2 GB（当前 {data_free_mb} MB），长时间录制可能提前写满。",
                evidence=[df_data_part.strip()],
                causes=["历史录制视频或日志未导出清理"],
                fixes=[FixSpec("six_clean_logs", "清理历史日志", "confirm", "调用 log_cleanup.sh 并清理旧日志释放空间")],
                steps=["先导出已录制视频，再释放存储空间"],
                impact="警告：剩余可录时长较短",
            )
        )

    if root_free_mb is not None and root_free_mb < 512:
        findings.append(
            Finding(
                "six_root_low",
                "存储",
                "warn",
                f"根分区剩余空间不足（{root_free_mb} MB）",
                f"根分区剩余 {root_free_mb} MB（低于 512 MB），后续固件升级可能因空间不足被拦截。",
                evidence=[df_root_part.strip()],
                causes=["系统日志或临时升级缓存未清理"],
                fixes=[FixSpec("six_clean_logs", "清理旧日志与缓存", "confirm", "清理 7 天前日志及临时缓存")],
                steps=["清理旧日志后再执行固件升级"],
                impact="警告：可能影响固件升级与服务写日志",
            )
        )

    # 时钟与同步（六目要求 MIN_YEAR = 2026）
    time_txt = sec.get("TIME", "")
    time_synced = "time_synced=present" in time_txt
    has_clock_sync = "clock_sync=present" in time_txt
    has_postdeploy = "postdeploy=present" in time_txt
    if year < SIX_MIN_YEAR:
        findings.append(
            Finding(
                "time_bad",
                "同步",
                "blocker",
                f"系统时间异常（当前年份 {year or '未知'} < {SIX_MIN_YEAR}）",
                f"六目固件要求系统年份不早于 {SIX_MIN_YEAR}（当前 {now_str or '未知'}），否则录制服务会直接拒录。",
                evidence=[f"dateiso={now_str}", time_txt.strip()],
                causes=["断电后未联网校时或 RTC 电池掉电"],
                fixes=[
                    FixSpec("phone_time_sync", "用手机时间离线校时", "safe", "直接将手机当前 UTC 时间写入设备并保存至硬件时钟（无需外网）"),
                    FixSpec("time_sync", "联网 NTP 校时", "confirm", "尝试 NTP 校时，无网时自动回退手机授时"),
                ],
                steps=["无外网直连 AP 时优先点击「用手机时间离线校时」"],
                impact="阻断：录制服务拒绝启动",
            )
        )
    elif not time_synced:
        findings.append(
            Finding(
                "time_unsynced",
                "同步",
                "warn",
                "尚未完成时钟同步标记（time_synced 缺失）",
                "当前系统年份正常，但未检测到 /run/cyber-cap/time_synced 标记，建议确认头腕时钟同步状态。",
                evidence=[time_txt.strip()],
                causes=["刚开机尚未完成 NTP/本地校时"],
                fixes=[FixSpec("phone_time_sync", "用手机时间离线校时", "safe", "立即对齐手机当前 UTC 时间并写入硬件时钟")],
                steps=["可一键用手机时间对齐，或接入可联网 Wi-Fi 等待自动校时"],
                impact="警告：多机时间戳可能存在偏差",
            )
        )
    if not has_clock_sync:
        findings.append(
            Finding(
                "clock_sync_missing",
                "同步",
                "warn",
                "缺少 /usr/local/bin/clock_sync 组件",
                "未找到六目时钟保护二进制 /usr/local/bin/clock_sync，无法保证录制期时钟防跳变保护。",
                evidence=[time_txt.strip()],
                causes=["固件安装不完整或版本过旧"],
                steps=["通过「升级与模型 → 六目设备」重新收敛安装最新固件"],
                impact="警告：录制期时钟同步保护缺失",
            )
        )

    # 音频设备简要检查
    audio_txt = sec.get("AUDIO", "")
    has_audio = "no soundcards" not in audio_txt.lower() and bool(re.search(r"^\s*\d+\s+\[", audio_txt, re.M))
    if not has_audio:
        findings.append(
            Finding(
                "snd_missing",
                "放音",
                "warn",
                "未检测到声卡设备",
                "读取 /proc/asound/cards 未发现可用声卡，语音播报/提示音可能无声。",
                evidence=[audio_txt[:240]],
                causes=["音频驱动未加载或功放硬件异常"],
                steps=["重启设备后复检；若仍无声请排查硬件"],
                impact="警告：设备语音提示可能不可用",
            )
        )

    # 录制状态
    rec_txt = sec.get("RECSTATE", "")
    rec_active = "active_flag=yes" in rec_txt or '"active":true' in rec_txt.replace(" ", "").lower()
    if rec_active:
        findings.append(
            Finding(
                "recording_active",
                "录制",
                "info",
                "设备当前正在录制中",
                "检测到 /run/cyber-cap/recording.active，此时不允许执行固件升级或重启服务。",
                evidence=[rec_txt[:260]],
                steps=["如需维护或升级，请先按停录键结束录制"],
                impact="提示：维护操作前需先停录",
            )
        )

    # 硬件遥测告警
    hw = _parse_hw_telemetry(sec.get("HW_V27", ""))
    _append_hw_findings(findings, hw)

    if not findings:
        findings.append(
            Finding(
                "all_ok",
                "系统",
                "info",
                "六目头戴体检全部通过",
                "核心服务、三路 USB 相机、YOLO 模型、存储卡与时钟状态均正常。",
                steps=["如需最终落盘验证，可在下方执行「设备官方自检」"],
                impact="提示：可正常开展现场采集",
            )
        )

    # 三大结论
    sound_v = "声卡在线，语音播报通道正常。" if has_audio else "未检测到声卡，语音提示可能异常。"
    if down_core:
        rec_v = f"核心服务异常（{len(down_core)} 项未运行），录制被阻断。"
    elif missing_cams:
        rec_v = f"缺少 {len(missing_cams)} 路 USB 相机节点，录制被阻断。"
    elif not data_mounted:
        rec_v = "存储卡 /data 未挂载，录制不可用。"
    elif year < SIX_MIN_YEAR:
        rec_v = f"系统年份异常（{year} < {SIX_MIN_YEAR}），录制会被拒绝。"
    elif identity_status != "通过":
        rec_v = "设备身份核验未通过，录制可能被拒。"
    else:
        rec_v = "六目录制前置条件就绪（4 项核心服务 + 3 路相机 + /data 存储均正常）。"

    if year < SIX_MIN_YEAR:
        sync_v = f"系统时间异常（{year}），请先执行离线手机授时。"
    elif time_synced and has_clock_sync:
        sync_v = "时间已同步且 clock_sync 就绪。"
    else:
        sync_v = "系统年份正常，但未检测到 time_synced 标记，建议校准时间。"

    device = {
        "family": "cybercap2",
        "serial": hw_serial or id_serial or "未知",
        "label": id_name or "六目头戴",
        "role": "head",
        "role_name": "六目头戴 (CyberCap2)",
        "version": version,
        "uptime": uptime,
        "load": load,
        "now": now_str or "未知",
        "identity": identity_status,
        "id_name": id_name or "未配号",
        "id_uuid": id_uuid,
        "id_serial": id_serial,
        "sd_mounted": data_mounted,
        "capd": len(down_core) == 0,
        "ampfix": True,
        "mute": False,
        "play_cmd": "",
        "sound_count": 0,
        "need_task": False,
        "year": year,
        "manifest": f"v{version}",
        "services_summary": f"{len(up_core)}/{len(SIX_CORE_SERVICES)} 运行中",
        "cameras_summary": f"{len(ok_cams)}/3 在线" + (f"（{'/'.join(ok_cams)}）" if ok_cams else ""),
        "yolo_status": yolo_status,
        "cust_free_mb": data_free_mb if data_free_mb is not None else root_free_mb,
        "root_free_mb": root_free_mb,
        "out_dir": "/data/datacollect/videos",
        "sync": "已同步" if time_synced else ("年份异常" if year < SIX_MIN_YEAR else "未标记"),
        "sync_head": "clock_sync 就绪" if has_clock_sync else "缺少 clock_sync",
        "temp_c": hw.get("temp_c"),
        "battery_pct": hw.get("battery_pct"),
        "battery_status": hw.get("battery_status"),
        "wifi_rssi": hw.get("wifi_rssi"),
        "npu_mhz": hw.get("npu_mhz"),
        "has_postdeploy": has_postdeploy,
    }
    return Diagnosis(host, D, sec, device, findings, {"sound": sound_v, "record": rec_v, "sync": sync_v})


# ---------- 六目腕表 (CyberWrist) 采集与诊断 ----------

def _collect_cyberwrist(c, on_log=None):
    def log(m):
        if on_log:
            try:
                on_log(m)
            except Exception:
                pass

    log("识别到六目腕表（CyberWrist），开始只读体检采集...")
    sec = {"_V27_FAMILY": "cyberwrist"}
    cmds = [
        ("SYS", "uname -a; echo uptime: $(cat /proc/uptime 2>/dev/null); echo loadavg: $(cat /proc/loadavg 2>/dev/null); echo dateiso: $(date '+%Y-%m-%d %H:%M:%S')"),
        ("PRODUCT", "echo serial: $(cat /product/serial_number 2>/dev/null); echo cpu_sn: $(awk -F: '/Serial/{gsub(/ /,\"\",$2);print $2;exit}' /proc/cpuinfo 2>/dev/null)"),
        ("IDJSON", "for f in /etc/cyber-wrist/device_id.json /root/cyberwrist/device_id.json /userdata/cyber-wrist/device_id.json /customer/cyber-wrist/device_id.json; do [ -f \"$f\" ] && { echo \"PATH=$f\"; cat \"$f\"; break; }; done"),
        ("VERSION", "echo installed: $(cat /root/cyberwrist/VERSION 2>/dev/null); cat /root/cyberwrist/PACKAGE_META 2>/dev/null"),
        ("SERVICES", "/etc/init.d/S99cyberwrist status 2>&1; echo '---'; ps w 2>/dev/null | grep -E 'cyberwrist|ota_agent|clock_sync|run_recorder' | grep -v grep"),
        ("MODULES", "lsmod 2>/dev/null | grep -E '8821cs|cw_fsync_gpio' || true"),
        ("YOLO", "MODEL=/root/cyberwrist/models/yolov8n.rknn; [ -f \"$MODEL\" ] && { echo \"exists=yes\"; sha256sum \"$MODEL\" 2>/dev/null; } || echo \"exists=no\"; echo \"expected=$(cat /root/cyberwrist/scripts/hand-model.sha256 2>/dev/null | awk '{print $1}')\""),
        ("STORAGE", "mount 2>/dev/null | grep -E 'sdcard|userdata|mmcblk' || true; echo '---'; df -m /userdata /mnt/sdcard / 2>&1"),
        ("RECSTATE", "echo busy=$([ -e /run/cyber-wrist/unified.busy ] && echo yes || echo no); cat /run/cyber-wrist/recording.state 2>/dev/null | head -c 400; echo ''; echo postdeploy=$([ -f /root/cyberwrist/scripts/postdeploy_check.sh ] && echo present || echo absent)"),
        ("HW_V27", HW_TELEMETRY_CMD),
    ]
    for key, cmd in cmds:
        sec[key] = _read_str(c, cmd, timeout=15)
    log("六目腕表只读采集完成，正在生成诊断结论...")
    return "/root/cyberwrist", sec


def _diagnose_cyberwrist(host, D, sec):
    Finding = doctor_core.Finding
    FixSpec = doctor_core.FixSpec
    Diagnosis = doctor_core.Diagnosis

    findings = []
    sys_txt = sec.get("SYS", "")
    now_str, year = _parse_date_info(sys_txt)
    uptime = _parse_uptime_str(sys_txt)
    load = _parse_load_str(sys_txt)

    prod = sec.get("PRODUCT", "")
    m_sn = re.search(r"serial:\s*(\S+)", prod)
    m_cpu = re.search(r"cpu_sn:\s*(\S+)", prod)
    hw_serial = (m_sn.group(1) if m_sn else "") or (m_cpu.group(1) if m_cpu else "")
    id_obj = _parse_id_json(sec.get("IDJSON", ""))
    identity_status, id_name, id_uuid, id_serial = _check_identity_common(
        findings, id_obj, hw_serial, ("CWL", "CWR"), "/etc/cyber-wrist/device_id.json"
    )
    role_name = "六目左腕 (CyberWrist)" if id_name.upper().startswith("CWL") else (
        "六目右腕 (CyberWrist)" if id_name.upper().startswith("CWR") else "六目腕表 (CyberWrist)"
    )

    m_ver = re.search(r"installed:\s*v?([0-9]+\.[0-9]+(?:\.[0-9]+)*)", sec.get("VERSION", ""))
    version = m_ver.group(1) if m_ver else "未知"

    # 进程检查
    svc_txt = sec.get("SERVICES", "")
    has_pipeline = "cyberwrist_pipeline" in svc_txt or "run_recorder.sh" in svc_txt
    has_hwctl = "cyberwrist_hwctl" in svc_txt
    has_health = "cyberwrist_health" in svc_txt
    missing_procs = [n for n, ok in [("cyberwrist_pipeline", has_pipeline), ("cyberwrist_hwctl", has_hwctl), ("cyberwrist_health", has_health)] if not ok]
    if missing_procs:
        findings.append(
            Finding(
                "cw_service_down",
                "录制",
                "blocker",
                f"腕表核心进程未运行（{', '.join(missing_procs)}）",
                "通过 S99cyberwrist 与进程表检查，腕表核心采集/控制守护进程缺失。",
                evidence=[svc_txt[:400]],
                causes=["进程异常退出或开机启动脚本未完成"],
                fixes=[
                    FixSpec("cw_restart", "保网重启腕表服务", "confirm", "执行 CW_KEEP_NETWORK=1 /etc/init.d/S99cyberwrist restart（不断 Wi-Fi）"),
                    FixSpec("reboot", "重启设备", "confirm", "sync 后重启腕表"),
                ],
                steps=["优先执行保网重启腕表服务；仍异常则重启整机"],
                impact="阻断：腕表无法录制或响应头戴指令",
            )
        )

    # 内核模块：帧同步 GPIO + Wi-Fi
    mod_txt = sec.get("MODULES", "")
    has_fsync = "cw_fsync_gpio" in mod_txt
    if not has_fsync:
        findings.append(
            Finding(
                "cw_fsync_missing",
                "同步",
                "blocker",
                "腕表帧同步驱动 cw_fsync_gpio 未加载",
                "lsmod 中未发现 cw_fsync_gpio 模块，腕表无法与六目头戴实现硬件帧同步。",
                evidence=[mod_txt.strip() or "(lsmod 未命中)"],
                causes=["驱动与内核版本不匹配或开机加载失败"],
                fixes=[FixSpec("reboot", "重启设备", "confirm", "重启腕表以重新加载驱动")],
                steps=["重启腕表复查；若仍未加载请重刷配套 CyberWrist 固件"],
                impact="阻断：头腕同步采集异常",
            )
        )

    # 腕表 YOLO 模型
    yolo_txt = sec.get("YOLO", "")
    yolo_ok = "exists=yes" in yolo_txt
    m_a = re.search(r"([0-9a-fA-F]{64})\s+/root/cyberwrist/models/yolov8n\.rknn", yolo_txt)
    m_e = re.search(r"expected=([0-9a-fA-F]{64})", yolo_txt)
    yolo_status = "正常"
    if not yolo_ok:
        yolo_status = "缺失"
        findings.append(
            Finding(
                "cw_yolo_missing",
                "系统",
                "warn",
                "腕表缺少 yolov8n.rknn 模型",
                "未找到 /root/cyberwrist/models/yolov8n.rknn。",
                evidence=[yolo_txt[:240]],
                steps=["通过「六目设备（头戴+腕部）」重新升级配套腕部固件"],
                impact="警告：腕部端侧检测不可用",
            )
        )
    elif m_a and m_e and m_a.group(1).lower() != m_e.group(1).lower():
        yolo_status = "校验不一致"
        findings.append(
            Finding(
                "cw_yolo_mismatch",
                "系统",
                "warn",
                "腕表 yolov8n.rknn 校验不一致",
                "模型摘要与 hand-model.sha256 不匹配。",
                evidence=[yolo_txt[:240]],
                steps=["重新部署 CyberWrist 固件包"],
                impact="警告：模型文件可能损坏",
            )
        )

    # 录制忙锁检查
    rec_txt = sec.get("RECSTATE", "")
    busy_flag = "busy=yes" in rec_txt
    rec_active = '"active":true' in rec_txt.replace(" ", "").lower()
    has_postdeploy = "postdeploy=present" in rec_txt
    if busy_flag and not rec_active:
        findings.append(
            Finding(
                "cw_busy_stale",
                "录制",
                "warn",
                "检测到残留的 unified.busy 占锁文件",
                "/run/cyber-wrist/unified.busy 存在但当前并未录制，可能导致升级或新录制被误判为忙碌。",
                evidence=[rec_txt[:260]],
                fixes=[FixSpec("cw_clear_busy", "清理残留占锁标记", "safe", "仅在确认未录制时删除 /run/cyber-wrist/unified.busy")],
                steps=["点击一键清理残留占锁后重试"],
                impact="警告：可能阻塞升级或新任务",
            )
        )

    # 时间检查
    if year < SIX_MIN_YEAR:
        findings.append(
            Finding(
                "time_bad",
                "同步",
                "blocker",
                f"腕表系统时间异常（{year or '未知'} < {SIX_MIN_YEAR}）",
                f"当前时间 {now_str or '未知'}，早于 {SIX_MIN_YEAR} 年。",
                evidence=[f"dateiso={now_str}"],
                fixes=[FixSpec("phone_time_sync", "用手机时间离线校时", "safe", "将手机当前 UTC 时间同步至腕表")],
                steps=["点击用手机时间离线校时，或接入已校时的六目头戴热点"],
                impact="阻断：时间戳异常可能拒录",
            )
        )

    # 存储（只在 mount 段检查挂载状态，避免 df stderr 误命中）
    st_parts = sec.get("STORAGE", "").split("---")
    mount_part = st_parts[0] if len(st_parts) > 0 else ""
    df_part = st_parts[-1] if len(st_parts) > 1 else ""
    sd_mounted = ("sdcard" in mount_part) or ("mmcblk" in mount_part)
    free_mb = _parse_df_avail_mb(df_part)

    hw = _parse_hw_telemetry(sec.get("HW_V27", ""))
    _append_hw_findings(findings, hw)

    if not findings:
        findings.append(
            Finding("all_ok", "系统", "info", "六目腕表体检全部通过", "核心进程、帧同步驱动、模型与时间状态均正常。")
        )

    rec_v = "腕表录制核心就绪。" if not missing_procs else f"缺少核心进程：{', '.join(missing_procs)}。"
    sync_v = "cw_fsync_gpio 已加载且时钟正常。" if (has_fsync and year >= SIX_MIN_YEAR) else "腕表帧同步驱动或时钟异常，请先处理阻断项。"
    device = {
        "family": "cyberwrist",
        "serial": hw_serial or id_serial or "未知",
        "label": id_name or "六目腕表",
        "role": "left" if id_name.upper().startswith("CWL") else ("right" if id_name.upper().startswith("CWR") else "wrist"),
        "role_name": role_name,
        "version": version,
        "uptime": uptime,
        "load": load,
        "now": now_str or "未知",
        "identity": identity_status,
        "id_name": id_name or "未配号",
        "id_uuid": id_uuid,
        "id_serial": id_serial,
        "sd_mounted": sd_mounted,
        "capd": len(missing_procs) == 0,
        "ampfix": True,
        "mute": False,
        "play_cmd": "",
        "sound_count": 0,
        "need_task": False,
        "year": year,
        "manifest": f"v{version}",
        "services_summary": f"{3 - len(missing_procs)}/3 核心进程在线",
        "cameras_summary": f"{len(hw.get('video_nodes') or [])} 个 video 节点",
        "yolo_status": yolo_status,
        "cust_free_mb": free_mb,
        "out_dir": "/userdata",
        "sync": "fsync 正常" if has_fsync else "缺少 cw_fsync_gpio",
        "sync_head": "已就绪" if has_fsync else "异常",
        "temp_c": hw.get("temp_c"),
        "battery_pct": hw.get("battery_pct"),
        "battery_status": hw.get("battery_status"),
        "wifi_rssi": hw.get("wifi_rssi"),
        "has_postdeploy": has_postdeploy,
    }
    return Diagnosis(host, D, sec, device, findings, {"sound": "腕表无独立外放扬声器，以头戴播报为准。", "record": rec_v, "sync": sync_v})


# ---------- 新增 RepairEngine 修复动作 ----------

def _phone_time_sync_impl(self):
    epoch = int(time.time())
    iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cmd = (
        f"if date -u -s '@{epoch}' >/dev/null 2>&1 || date -u -s '{iso}' >/dev/null 2>&1; then "
        "  echo TIME_SET_OK; "
        "  hwclock -w >/dev/null 2>&1 || true; "
        "  if [ -d /etc/cyber-cap ]; then "
        "    mkdir -p /run/cyber-cap 2>/dev/null || true; "
        "    date -u '+%Y-%m-%dT%H:%M:%SZ phone_sync' > /run/cyber-cap/time_synced 2>/dev/null || true; "
        "  fi; "
        "else "
        "  echo TIME_SET_FAIL; "
        "fi; "
        "date '+%Y-%m-%d %H:%M:%S'"
    )
    out = _sh_str(self, cmd, timeout=20)
    m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", out)
    if "TIME_SET_OK" in out and m and int(m.group(1)[:4]) >= SIX_MIN_YEAR:
        return True, f"已用手机时间离线校时（设备当前：{m.group(1)}）"
    return False, f"离线校时未能生效（可能需要 root 权限）：{out.strip()[:140]}"


def _six_restart_services_impl(self):
    svcs = " ".join(SIX_CORE_SERVICES)
    cmd = (
        f"for s in {svcs}; do systemctl restart \"$s\" 2>&1 || true; done; "
        "sleep 2; "
        f"for s in {svcs}; do printf '%s=%s ' \"$s\" \"$(systemctl is-active \"$s\" 2>/dev/null || echo inactive)\"; done"
    )
    out = _sh_str(self, cmd, timeout=45).strip()
    bad = [s for s in SIX_CORE_SERVICES if f"{s}=active" not in out]
    if not bad:
        return True, f"六目 4 项核心服务已全部恢复运行（{out}）"
    return False, f"仍有服务未就绪：{', '.join(bad)}（{out[:160]}）"


def _six_udev_reload_impl(self):
    cmd = (
        "udevadm control --reload-rules 2>&1 || true; "
        "udevadm trigger --subsystem-match=video4linux 2>&1 || true; "
        "sleep 1; "
        "for d in /dev/video_front /dev/video_down /dev/video_side; do "
        "  [ -e \"$d\" ] && printf '%s=OK ' \"$d\" || printf '%s=MISSING ' \"$d\"; "
        "done"
    )
    out = _sh_str(self, cmd, timeout=25).strip()
    missing = [d for d, _ in SIX_CAM_LINKS if f"{d}=OK" not in out]
    if not missing:
        return True, f"三路相机 udev 节点已全部就绪（{out}）"
    return False, f"重载后仍缺节点：{', '.join(missing)}（请检查物理 USB 接线）"


def _six_mount_data_impl(self):
    cmd = (
        "mkdir -p /data; "
        "if mountpoint -q /data 2>/dev/null; then echo ALREADY_MOUNTED; exit 0; fi; "
        "DEV=$(ls /dev/mmcblk1p[0-9] /dev/mmcblk1 2>/dev/null | head -n1); "
        "[ -n \"$DEV\" ] || { echo NO_MMCBLK1; exit 1; }; "
        "mount \"$DEV\" /data 2>&1 || mount -t exfat \"$DEV\" /data 2>&1 || mount -t vfat \"$DEV\" /data 2>&1; "
        "mountpoint -q /data && echo MOUNTED:$DEV || echo MOUNT_FAIL"
    )
    out = _sh_str(self, cmd, timeout=25).strip()
    if "ALREADY_MOUNTED" in out or "MOUNTED:" in out:
        return True, f"/data 存储卡已挂载（{out}）"
    if "NO_MMCBLK1" in out:
        return False, "未检测到 /dev/mmcblk1 卡设备，请先插卡或检查卡槽"
    return False, f"挂载失败：{out[:160]}"


def _six_clean_logs_impl(self):
    cmd = (
        "before=$(df -m / | tail -n1 | awk '{print $4}'); "
        "[ -x /usr/local/bin/log_cleanup.sh ] && /usr/local/bin/log_cleanup.sh >/dev/null 2>&1 || true; "
        "journalctl --vacuum-time=7d >/dev/null 2>&1 || true; "
        "find /var/log /tmp -maxdepth 3 -type f -name '*.log*' -mtime +7 -delete 2>/dev/null || true; "
        "after=$(df -m / | tail -n1 | awk '{print $4}'); "
        "echo \"free_mb=${before}->${after}\""
    )
    out = _sh_str(self, cmd, timeout=35).strip()
    m = re.search(r"free_mb=(\d+)->(\d+)", out)
    if not m:
        return False, f"清理日志执行异常：{out[:140]}"
    return True, f"已清理旧日志（根分区可用空间 {m.group(1)} MB → {m.group(2)} MB）"


def _cw_restart_impl(self):
    cmd = "CW_KEEP_NETWORK=1 /etc/init.d/S99cyberwrist restart 2>&1; sleep 2; /etc/init.d/S99cyberwrist status 2>&1"
    out = _sh_str(self, cmd, timeout=35).strip()
    ok = "cyberwrist_pipeline" in out or "running" in out.lower()
    return ok, ("已保网重启腕表服务" if ok else f"重启后状态异常：{out[:160]}")


def _cw_clear_busy_impl(self):
    cmd = (
        "if [ -f /run/cyber-wrist/recording.state ] && grep -Eq '\"active\"[[:space:]]*:[[:space:]]*true' /run/cyber-wrist/recording.state; then "
        "  echo STILL_RECORDING; exit 1; "
        "fi; "
        "rm -f /run/cyber-wrist/unified.busy && echo CLEARED"
    )
    out = _sh_str(self, cmd, timeout=15).strip()
    if "CLEARED" in out:
        return True, "已清理残留的 /run/cyber-wrist/unified.busy 占锁文件"
    if "STILL_RECORDING" in out:
        return False, "腕表当前确实处于录制状态，已拒绝清理占锁"
    return False, f"清理失败：{out[:120]}"


# ---------- 电量快速预检 (#05) ----------

def _read_remote_battery(host, password, port=22):
    """快速只读查询设备电池电量（最多 3 秒，任何失败静默返回 None）。"""
    client = None
    try:
        pw = (password or "").strip() or ssh_common.DEFAULT_PASSWORD
        client, _, _ = ssh_common.open_ssh(
            host, pw, port=port, users=("cat", "root", "orbbec"), allow_factory=True, timeout=3
        )
        cmd = (
            "for p in /sys/class/power_supply/*; do "
            "  [ -r \"$p/capacity\" ] && { printf '%s %s\\n' \"$(cat \"$p/capacity\" 2>/dev/null)\" \"$(cat \"$p/status\" 2>/dev/null)\"; break; }; "
            "done"
        )
        _, out, _ = ssh_common.exec_cmd(client, cmd, timeout=3)
        parts = (out or "").strip().split(None, 1)
        if parts and parts[0].isdigit():
            pct = int(parts[0])
            st = parts[1].strip() if len(parts) > 1 else ""
            if 0 <= pct <= 100:
                return pct, st
    except Exception:
        pass
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return None, ""


# ---------- SSRF 与安全防护 (#25 / #26) ----------

def _is_safe_private_ip(ip):
    """检查单个 IP 对象：解包 IPv4-mapped IPv6，拒绝回环/未指定(0.0.0.0/::)/组播/公网地址。"""
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    return bool(ip.is_private or ip.is_link_local)


def _is_allowed_camera_host(host):
    """只允许局域网私网 IP / 链路本地地址，拦截 loopback、0.0.0.0/:: 及公网 SSRF。"""
    h = str(host or "").strip().lower().strip("[]")
    if not h or h in ("localhost", "ip6-localhost", "localhost.localdomain") or h.endswith(".localhost") or h == "localhost.local":
        return False
    try:
        ip = ipaddress.ip_address(h)
        return _is_safe_private_ip(ip)
    except ValueError:
        try:
            infos = socket.getaddrinfo(h, None)
            if not infos:
                return False
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if not _is_safe_private_ip(ip):
                    return False
            return True
        except Exception:
            return False


_LAN_LOCK = threading.Lock()
_LAN_FAILS = {}        # client_ip -> (count, blocked_until)
_LAN_LAST_ACTIVE = 0.0
_LAN_IDLE_TIMEOUT = 1800  # 30 分钟空闲自动关闭
_LAN_WATCHDOG_STARTED = False


def _lan_touch():
    global _LAN_LAST_ACTIVE
    _LAN_LAST_ACTIVE = time.monotonic()


def _ensure_lan_watchdog():
    global _LAN_WATCHDOG_STARTED
    with _LAN_LOCK:
        if _LAN_WATCHDOG_STARTED:
            return
        _LAN_WATCHDOG_STARTED = True

    def _loop():
        while True:
            time.sleep(30)
            try:
                if server.LAN.get("enabled") and _LAN_LAST_ACTIVE > 0:
                    if time.monotonic() - _LAN_LAST_ACTIVE > _LAN_IDLE_TIMEOUT:
                        server.lan_stop()
            except Exception:
                pass

    threading.Thread(target=_loop, name="doctor-lan-watchdog", daemon=True).start()


def _append_audit_record(kind, host, results, extra=None):
    """向 server.AUDIT_LOG 追加一条结构化运维审计记录。"""
    try:
        os.makedirs(server.AUDIT_DIR, exist_ok=True)
        rec = {
            "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "kind": kind,
            "host": host or server.STATE.get("host") or "",
            "user": server.STATE.get("user") or "",
            "results": results,
        }
        if extra:
            rec.update(extra)
        with open(server.AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _upload_dir():
    base = os.path.dirname(server.WEB_DIR) if getattr(server, "WEB_DIR", "") else "/tmp/doctor"
    d = os.path.join(base, "uploads")
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup_old_uploads(kind, keep_path):
    """只保留每种类型最新上传的 1 份临时包，避免手机存储堆积。"""
    try:
        udir = _upload_dir()
        prefix = f"{kind}_"
        for fn in os.listdir(udir):
            fp = os.path.join(udir, fn)
            if fn.startswith(prefix) and os.path.abspath(fp) != os.path.abspath(keep_path):
                try:
                    os.remove(fp)
                except Exception:
                    pass
    except Exception:
        pass


def _is_safe_local_prepare_path(path):
    """局域网协同请求调用 /api/upgrade/prepare 时，仅允许 app 自有目录文件。"""
    try:
        real = os.path.realpath(path)
        base = os.path.realpath(os.path.dirname(server.WEB_DIR))
        return real.startswith(base + os.sep)
    except Exception:
        return False


def _bino_wrist_record_control(host, password, action="start", port=22):
    """复用双目 OrbbecCap 官方 rec_key.sh + selfcheck.active 机制下发/停止测试录制任务（仅走腕部热点直连 192.168.60.1）。"""
    host = "192.168.60.1"
    ctx = server.camera_context()
    net_mode = ctx.get("net_mode")
    if net_mode == "none":
        return {"ok": False, "error_code": "no_wifi", "error": "请先连接双目腕部设备 Wi-Fi 热点（密码：cyber6688）"}
    if net_mode != "wrist_ap" and not ctx.get("has_wrist_if"):
        cur = ctx.get("net_label") or "非腕部热点"
        return {
            "ok": False,
            "error_code": "wrong_ap",
            "error": f"当前未连接腕部热点（检测到：{cur}），请先将手机 Wi-Fi 切换至双目腕部自身热点（密码：cyber6688）",
            "hint": "腕部测试预览已统一为手机直连腕部热点（固定网关 192.168.60.1），无需连接共同路由器或头戴热点。",
        }

    client = None
    try:
        pw = (password or "").strip() or ssh_common.DEFAULT_PASSWORD
        client, username, used_pw = ssh_common.open_ssh(
            host, pw, port=port, users=("root", "orbbec", "cat"), allow_factory=True, timeout=5
        )
        if action == "status":
            cmd = (
                "RT=/tmp/orbbeccap; "
                "echo active=$([ -e \"$RT/recording.active\" ] && echo yes || echo no); "
                "echo selfcheck=$([ -e \"$RT/selfcheck.active\" ] && echo yes || echo no); "
                "echo rec_key=$([ -x /customer/orbbeccap/current/scripts/rec_key.sh ] && echo yes || echo no)"
            )
            _, out, _ = ssh_common.exec_cmd(client, cmd, timeout=8)
            active = "active=yes" in out
            return {"ok": True, "recording": active, "selfcheck": "selfcheck=yes" in out, "raw": out.strip()}

        if action == "stop":
            script = (
                "set -e\n"
                "RT=/tmp/orbbeccap\n"
                "RK=/customer/orbbeccap/current/scripts/rec_key.sh\n"
                "if [ -e \"$RK\" ] && [ -e \"$RT/recording.active\" ]; then sh \"$RK\" stop || true; fi\n"
                "rm -f \"$RT/selfcheck.active\"\n"
                "sleep 1\n"
                "echo active=$([ -e \"$RT/recording.active\" ] && echo yes || echo no)\n"
            )
            full_cmd = ssh_common.sudo_script_cmd(script, username, used_pw)
            rc, out, err = ssh_common.exec_cmd(client, full_cmd, timeout=15)
            out_s = out or ""
            if rc != 0 or "active=" not in out_s:
                _append_audit_record("wrist_task", host, [{"key": "bino_wrist_stop", "ok": False, "msg": f"停录执行失败(rc={rc})"}])
                return {"ok": False, "error": f"停止双目腕部测试录制失败：{(err or out_s).strip()[:140] or f'退出码 {rc}'}"}
            still_on = "active=yes" in out_s
            _append_audit_record("wrist_task", host, [{"key": "bino_wrist_stop", "ok": not still_on, "msg": "停止双目腕部测试录制"}])
            return {
                "ok": True,
                "recording": still_on,
                "message": "已发送停止录制指令" if not still_on else "已发送停录指令，设备正在收尾写入",
            }

        # action == "start": 复用 OrbbecCap 官方 selfcheck.active + rec_key.sh start 触发录制推流
        script = (
            "set -e\n"
            "RT=/tmp/orbbeccap\n"
            "RK=/customer/orbbeccap/current/scripts/rec_key.sh\n"
            "if [ ! -e \"$RK\" ]; then echo ERR_NO_REC_KEY; exit 12; fi\n"
            "mkdir -p \"$RT\"\n"
            "if [ -e \"$RT/recording.active\" ]; then echo ALREADY_RECORDING; exit 0; fi\n"
            "touch \"$RT/selfcheck.active\"\n"
            "sh \"$RK\" start 2>&1 || true\n"
            "for i in 1 2 3 4 5 6; do\n"
            "  [ -e \"$RT/recording.active\" ] && { echo STARTED_OK; exit 0; }\n"
            "  sleep 1\n"
            "done\n"
            "rm -f \"$RT/selfcheck.active\"\n"
            "echo START_PENDING\n"
        )
        full_cmd = ssh_common.sudo_script_cmd(script, username, used_pw)
        rc, out, err = ssh_common.exec_cmd(client, full_cmd, timeout=20)
        combined = ((out or "") + "\n" + (err or "")).strip()
        if "ERR_NO_REC_KEY" in combined:
            return {
                "ok": False,
                "error_code": "no_rec_key",
                "error": "目标设备未找到双目录制触发脚本（rec_key.sh），请确认连接的是双目腕部而非六目腕部",
            }
        started = ("STARTED_OK" in combined) or ("ALREADY_RECORDING" in combined)
        _append_audit_record("wrist_task", host, [{"key": "bino_wrist_start", "ok": started, "msg": "双目腕部下发测试录制任务"}])
        if started:
            return {
                "ok": True,
                "recording": True,
                "message": "设备已在录制推流，正在打开在线预览" if "ALREADY_RECORDING" in combined else "已下发测试录制任务并进入推流，正在打开预览",
            }
        return {
            "ok": False,
            "recording": False,
            "error_code": "not_recording",
            "error": "请确认已成功下发录制任务，设备处于录制推流状态",
            "hint": "已触发录制键但设备尚未进入录制态，请检查双目腕部是否插卡、时间及身份是否正常（也可切到「设备体检」排查）。",
        }
    except Exception as exc:
        msg = str(exc)
        return {
            "ok": False,
            "error_code": "ssh_failed",
            "error": f"无法连接双目腕部 {host} 下发录制任务：{msg}",
            "hint": "请确认手机已连接目标双目腕部热点（密码：cyber6688），且 SSH 密码正确（默认 cyber2077）。",
        }
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _enrich_camera_probe_by_scene(res, scene, target, ctx):
    """按场景（head / bino_wrist / six_wrist）补充精准中文防呆报错与提示，杜绝白屏。"""
    scene = (scene or "head").strip().lower()
    net_mode = (ctx or {}).get("net_mode") or ""
    out = dict(res or {})
    out["scene"] = scene
    out["context"] = ctx

    if not out.get("ok"):
        raw_err = str(out.get("error") or "")
        # 保留 SSRF 安全拦截与目标格式校验错误，避免被场景话术掩盖
        if any(k in raw_err for k in ("安全限制", "格式无效", "不支持的协议", "超出范围", "端口号")):
            out["error_code"] = "invalid_or_blocked_target"
            return out

        if net_mode == "none":
            if scene in ("bino_wrist", "six_wrist"):
                out["error_code"] = "no_wifi"
                out["error"] = "请先连接对应腕部设备 Wi-Fi 热点（密码：cyber6688）"
                out["hint"] = "请点击「复制密码」并打开手机 Wi-Fi 设置，连接对应腕部设备热点后再重试。"
            else:
                out["error_code"] = "no_wifi"
                out["error"] = "未检测到 Wi-Fi 连接，请先连接头戴热点（密码：cyber6688）或同局域网 Wi-Fi"
                out["hint"] = "连接头戴热点后默认地址为 192.168.50.1，并确保头戴已开始录制。"
            return out

        if scene == "six_wrist":
            out["error_code"] = "six_wrist_unreachable"
            out["error"] = "无法连接到 192.168.60.1，请确认已连接六目腕部热点（而非头戴热点 192.168.50.1 或普通 Wi-Fi）"
            if net_mode == "ap":
                out["hint"] = "当前检测到手机连接在头戴热点（192.168.50.x），请切换到六目腕部热点（密码：cyber6688）后点击「立即连接预览」。"
            elif net_mode == "lan":
                out["hint"] = "当前处于普通局域网 Wi-Fi，请切换到六目腕部热点（密码：cyber6688），连上后无需下发任务即可直看 192.168.60.1。"
            else:
                out["hint"] = "已连接 192.168.60.x 热点但 192.168.60.1 预览服务未响应，请确认六目腕部已开机就绪。"
            return out

        if scene == "bino_wrist":
            out["error_code"] = "bino_wrist_unreachable"
            if net_mode != "wrist_ap" and not (ctx or {}).get("has_wrist_if"):
                cur = (ctx or {}).get("net_label") or "非腕部热点"
                out["error"] = f"无法连接到 192.168.60.1，当前检测到的是{cur}，请将手机 Wi-Fi 切至双目腕部自身热点（密码：cyber6688）"
                out["hint"] = "腕部仅支持手机直连腕部热点（192.168.60.1），不要连接共同路由器或头戴热点。"
            else:
                out["error"] = "请确认已成功下发录制任务，设备处于录制推流状态"
                out["hint"] = "已连接腕部热点，请点击「下发测试录制任务并预览」启动推流后再查看单画面预览。"
            return out

        # head 场景兜底提示
        if net_mode == "wrist_ap":
            out["hint"] = "当前检测到手机连接的是腕部热点（192.168.60.x）；如需查看头戴画面请切接头戴热点（192.168.50.1），查看腕部请切到「腕部测试预览」。"
        elif not out.get("hint"):
            out["hint"] = "连接对应网络/热点（默认密码 cyber6688），并确保头戴已开始录制后查看实时画面。"
        return out

    # 探活成功时的业务前置状态防呆
    if scene == "bino_wrist" and out.get("recording") is False:
        out["recording_blocked"] = True
        out["hint"] = "请确认已成功下发录制任务，设备处于录制推流状态（可直接点击「下发测试录制任务并预览」）。"
    elif scene == "six_wrist":
        out["hint"] = "已直连六目腕部 192.168.60.1（无需下发录制任务），直接展示实时视频画面。"
    elif scene == "head" and out.get("recording") is False:
        out["hint"] = "设备已连通但尚未开始录制。请确保头戴已开始录制后查看实时画面。"
    return out


# ---------- 安装全部 v2.7 Hook ----------

def install():
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True

    # 1. 包装 doctor_core.collect & diagnose（六目 + 腕表 + 通用硬件遥测）
    orig_collect = doctor_core.collect
    orig_diagnose = doctor_core.diagnose

    def v27_collect(c, on_log=None):
        family = _detect_family(c)
        if family == "cybercap2":
            return _collect_six_head(c, on_log=on_log)
        if family == "cyberwrist":
            return _collect_cyberwrist(c, on_log=on_log)
        D, sec = orig_collect(c, on_log=on_log)
        sec["_V27_FAMILY"] = "orbbec"
        # 修复原版 IDJSON 因 ls -l 4 个路径打印 No such file 以及 head -c 1500 截断导致的身份误报
        try:
            clean_id = _read_str(
                c,
                "for f in /etc/cyber-cap/device_id.json /customer/cyber-cap/device_id.json "
                "/etc/cyber-wrist/device_id.json /customer/cyber-wrist/device_id.json /root/cyberwrist/device_id.json; do "
                "  [ -f \"$f\" ] && { echo \"idfile: $f\"; cat \"$f\"; echo ''; break; }; "
                "done",
                timeout=10,
            )
            if "idfile:" in clean_id:
                sec["IDJSON"] = clean_id
        except Exception:
            pass
        try:
            sec["HW_V27"] = _read_str(c, HW_TELEMETRY_CMD, timeout=10)
        except Exception:
            sec["HW_V27"] = ""
        return D, sec

    def v27_diagnose(host, D, sec):
        fam = sec.get("_V27_FAMILY")
        if fam == "cybercap2":
            return _diagnose_six_head(host, D, sec)
        if fam == "cyberwrist":
            return _diagnose_cyberwrist(host, D, sec)
        diag = orig_diagnose(host, D, sec)
        # 修复双目身份校验：支持带前导零编号（如 OC001/OWL001/0012）与前导零序列号，清除 ls -l 导致的 identity_missing 假阳性
        id_obj = _parse_id_json(sec.get("IDJSON", ""))
        if id_obj:
            rn = str(id_obj.get("readable_name") or "").strip()
            du = str(id_obj.get("device_id") or "").strip()
            su = str(id_obj.get("serial_id") or "").strip()
            uuid_ok = bool(du) and du != ZERO_UUID and bool(UUID_RE.match(du))
            name_ok = not _is_placeholder_name(rn)
            if rn:
                diag.device["id_name"] = rn
            if du:
                diag.device["id_uuid"] = du
            if su:
                diag.device["id_serial"] = su
            if name_ok and uuid_ok:
                # 只要身份文件存在且编号非全零占位、UUID 合法，则移除误报的 identity_missing
                before_len = len(diag.findings)
                diag.findings = [f for f in diag.findings if _finding_id(f) != "identity_missing"]
                if len(diag.findings) != before_len:
                    if diag.device.get("identity") in ("缺失", "缺省", "未知"):
                        diag.device["identity"] = "通过"
                    rec_v = str((diag.verdict or {}).get("record") or "")
                    if "设备身份缺失" in rec_v:
                        diag.verdict["record"] = "设备身份核验通过，录制前置条件未见明显阻断。"

        hw = _parse_hw_telemetry(sec.get("HW_V27", ""))
        diag.device["family"] = "orbbec"
        diag.device["temp_c"] = hw.get("temp_c")
        diag.device["battery_pct"] = hw.get("battery_pct")
        diag.device["battery_status"] = hw.get("battery_status")
        diag.device["wifi_rssi"] = hw.get("wifi_rssi")
        _append_hw_findings(diag.findings, hw)
        # 为双目 time_bad / time_unsynced 自动补充离线手机授时选项（使用 _finding_id 避免 Finding.fid AttributeError）
        for f in diag.findings:
            if _finding_id(f) in ("time_bad", "time_unsynced"):
                has_phone = any(fx.key == "phone_time_sync" for fx in (getattr(f, "fixes", None) or []))
                if not has_phone:
                    f.fixes.insert(
                        0,
                        doctor_core.FixSpec(
                            "phone_time_sync",
                            "用手机时间离线校时",
                            "safe",
                            "直接将手机 UTC 时间写入设备并同步 RTC（AP 直连无外网可用）",
                        ),
                    )
        # Diagnosis.__init__ 预先计算了 scores/overall，修正/追加告警后必须重算
        diag.scores = diag._scores()
        diag.overall = diag._overall()
        return diag

    doctor_core.collect = v27_collect
    doctor_core.diagnose = v27_diagnose

    # 1b. 修复 server.job_repair：重启/服务重拉后不再 0 秒抢跑重检导致报出更多新错
    orig_job_repair = server.job_repair

    def v27_job_repair(actions):
        with server.LOCK:
            client = server.STATE.get("client")
            diag = server.STATE.get("diag")
            host = server.STATE.get("host")
        if not client or not diag:
            raise RuntimeError("还没有体检结果，请先连接设备")

        eng = doctor_core.RepairEngine(client, diag)
        results = []
        did_reboot = False
        need_settle = False
        ordered_actions = [k for k in actions if k != "reboot"] + [k for k in actions if k == "reboot"]
        for key in ordered_actions:
            if key not in server.REPAIR_WHITELIST:
                results.append({"key": key, "ok": False, "msg": "不在修复白名单"})
                continue
            if key not in server.EXTRA_ACTIONS and not eng.available(key):
                results.append({"key": key, "ok": False, "msg": "当前问题清单里没有该修复项"})
                continue
            server.log_line(f"执行修复：{key} ...")
            ok, msg = eng.run(key)
            server.log_line(f"  {'成功' if ok else '失败'}：{msg}")
            results.append({"key": key, "ok": ok, "msg": msg})
            if ok and key == "reboot":
                did_reboot = True
                break
            if ok and key in ("restart_capd", "six_restart_services", "cw_restart", "six_udev_reload", "sd_mount", "six_mount_data", "time_sync", "phone_time_sync"):
                need_settle = True

        if did_reboot:
            server.log_line("已下发重启，跳过立即重检（请待设备约 30 秒上线后再重新体检）")
            with server.LOCK:
                server.STATE["repair_results"] = results
                out_res = {"diag": diag.as_dict(), "repairs": results}
                server.JOB["result"] = out_res
            server.write_audit(results)
            return out_res

        if need_settle:
            server.log_line("等待设备服务稳定（4 秒）后再重新体检 ...")
            time.sleep(4.0)

        server.log_line("重新体检 ...")
        try:
            D, sec = doctor_core.collect(client, on_log=lambda m: server.log_line(m))
            new_diag = doctor_core.diagnose(host, D, sec)
        except Exception as exc:
            server.log_line(f"自动重检暂未完成（{exc}），保留修复结果，请稍后手动点「重新体检」")
            new_diag = diag

        with server.LOCK:
            server.STATE["diag"] = new_diag
            server.STATE["repair_results"] = results
            out_res = {"diag": new_diag.as_dict(), "repairs": results}
            server.JOB["result"] = out_res
        server.write_audit(results)
        return out_res

    server.job_repair = v27_job_repair

    # 1c. 修复 server.parse_inventory：带前导零的编号/序列号不误报异常
    orig_parse_inv = server.parse_inventory

    def v27_parse_inventory(host, text, via="直连"):
        item = orig_parse_inv(host, text, via)
        if isinstance(item, dict) and isinstance(item.get("issues"), list):
            # 序列号仅差前导 0 属于兼容格式，降级为 info 且不判定为异常
            for iss in item["issues"]:
                if isinstance(iss, dict) and "缺前导0" in str(iss.get("text") or ""):
                    iss["level"] = "info"
            item["ok"] = not any(x.get("level") == "error" for x in item["issues"])
        return item

    server.parse_inventory = v27_parse_inventory

    # 2. 扩展 RepairEngine 白名单修复动作（含离线授时回退）
    orig_time_sync = doctor_core.RepairEngine._do_time_sync

    def v27_time_sync(self):
        ok, msg = orig_time_sync(self)
        if ok:
            return ok, msg
        p_ok, p_msg = _phone_time_sync_impl(self)
        if p_ok:
            return True, f"外网 NTP 不可用，已自动切换手机离线授时：{p_msg}"
        return False, f"{msg}；离线授时也失败：{p_msg}"

    doctor_core.RepairEngine._do_time_sync = v27_time_sync
    doctor_core.RepairEngine._do_phone_time_sync = _phone_time_sync_impl
    doctor_core.RepairEngine._do_six_restart_services = _six_restart_services_impl
    doctor_core.RepairEngine._do_six_udev_reload = _six_udev_reload_impl
    doctor_core.RepairEngine._do_six_mount_data = _six_mount_data_impl
    doctor_core.RepairEngine._do_six_clean_logs = _six_clean_logs_impl
    doctor_core.RepairEngine._do_cw_restart = _cw_restart_impl
    doctor_core.RepairEngine._do_cw_clear_busy = _cw_clear_busy_impl

    # 同步扩展 server.py 静态修复白名单，避免 job_repair 拒绝新增动作
    v27_fixes = {
        "phone_time_sync",
        "six_restart_services",
        "six_udev_reload",
        "six_mount_data",
        "six_clean_logs",
        "cw_restart",
        "cw_clear_busy",
    }
    if hasattr(server, "REPAIR_WHITELIST") and isinstance(server.REPAIR_WHITELIST, set):
        server.REPAIR_WHITELIST.update(v27_fixes)
    if hasattr(server, "EXTRA_ACTIONS") and isinstance(server.EXTRA_ACTIONS, set):
        server.EXTRA_ACTIONS.update(v27_fixes)

    # 3. 包装 upgrade.precheck：补充设备电量预检 (#05)
    orig_precheck = upgrade.precheck

    def v27_precheck(host, password, port=22, expected_serial="", target_kind="bino"):
        res = orig_precheck(host, password, port=port, expected_serial=expected_serial, target_kind=target_kind)
        if isinstance(res, dict) and not res.get("error"):
            pct, bst = _read_remote_battery(host, password, port=port)
            if pct is not None:
                res["battery_pct"] = pct
                res["battery_status"] = bst
                charging = str(bst).lower() in ("charging", "full")
                if pct <= 20 and not charging:
                    res["battery_warning"] = f"警告：设备当前电量仅 {pct}%（未充电），升级途中可能断电，强烈建议接通电源后再继续！"
        return res

    upgrade.precheck = v27_precheck

    # 4. 包装 upgrade._publish_result：升级完成写入审计日志 (#22)
    if hasattr(upgrade, "_publish_result"):
        orig_pub = upgrade._publish_result

        def v27_publish_result(state, result):
            orig_pub(state, result)
            try:
                snap = upgrade.state_snapshot()
                _append_audit_record(
                    "upgrade",
                    snap.get("host", ""),
                    [{
                        "key": f"upgrade_{snap.get('target_kind', 'bino')}",
                        "ok": state == "done",
                        "msg": f"状态={state} 目标版本={result.get('version') or (snap.get('pkg') or {}).get('version') or '-'} 模式={snap.get('upgrade_mode', '')}",
                    }],
                    extra={"state": state, "target_kind": snap.get("target_kind", "bino")},
                )
            except Exception:
                pass

        upgrade._publish_result = v27_publish_result

    # 5. 包装相机上下文与目标解析：识别 192.168.60.x 腕部热点 + SSRF 防护 (#25)
    orig_cam_ctx = server.camera_context

    def v27_camera_context():
        ctx = orig_cam_ctx()
        try:
            ifs = ctx.get("local_ifs") or []
            wrist_if = next((x for x in ifs if str(x.get("ip") or "").startswith("192.168.60.")), None)
            head_if = next((x for x in ifs if str(x.get("ip") or "").startswith("192.168.50.")), None)
            if wrist_if and not head_if:
                ctx = dict(ctx)
                ctx["net_mode"] = "wrist_ap"
                ctx["has_wrist_if"] = True
                ctx["net_label"] = "腕部热点直连模式 (192.168.60.1)"
                ctx["net_desc"] = f"手机当前接入 {wrist_if.get('ip')}（{wrist_if.get('ifname', '')}），默认腕部网关为 192.168.60.1"
                ctx["gateway"] = "192.168.60.1"
                ctx["wrist_suggested_ip"] = "192.168.60.1"
            elif head_if:
                ctx = dict(ctx)
                ctx["net_mode"] = "ap"
                ctx["has_wrist_if"] = bool(wrist_if)
                ctx["net_label"] = "头戴热点直连模式 (192.168.50.1)"
                ctx["gateway"] = "192.168.50.1"
        except Exception:
            pass
        return ctx

    server.camera_context = v27_camera_context

    orig_parse_cam = server._parse_camera_target

    def v27_parse_camera_target(raw_target, raw_port=None, raw_path="/"):
        parsed = orig_parse_cam(raw_target, raw_port=raw_port, raw_path=raw_path)
        host = parsed.get("host", "")
        if not _is_allowed_camera_host(host):
            raise ValueError(f"出于安全限制，实时镜头仅允许访问局域网/设备私网地址（已拒绝：{host}）")
        return parsed

    server._parse_camera_target = v27_parse_camera_target

    # 6. 包装局域网 PIN 校验（防爆破限流 + 30 分钟空闲自动关闭 #26）
    orig_lan_gate = server.Handler._lan_gate
    orig_lan_start = server.lan_start

    def v27_lan_start():
        res = orig_lan_start()
        _lan_touch()
        _ensure_lan_watchdog()
        return res

    server.lan_start = v27_lan_start

    def v27_lan_gate(self):
        token = getattr(self.server, "lan_token", None)
        if not token:
            return True
        cip = (self.client_address[0] if getattr(self, "client_address", None) else "unknown")
        now = time.monotonic()
        with _LAN_LOCK:
            cnt, until = _LAN_FAILS.get(cip, (0, 0.0))
            if until > now:
                wait_s = int(until - now) + 1
                self._json({"error": f"访问码错误次数过多，请 {wait_s} 秒后再试"}, 429)
                return False

        # 检测是否在提交错误 PIN（覆盖 ?k= 查询参数、Cookie 伪造以及未鉴权 /api/ 撞库）
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        submitted_k = (qs.get("k") or [""])[0]
        submitted_cookie = self._cookie("doctor_key")
        ok = orig_lan_gate(self)
        if ok:
            _lan_touch()
            with _LAN_LOCK:
                _LAN_FAILS.pop(cip, None)
        elif submitted_k or submitted_cookie or parsed.path.startswith("/api/"):
            with _LAN_LOCK:
                cnt, _ = _LAN_FAILS.get(cip, (0, 0.0))
                cnt += 1
                blocked_until = (now + 60.0) if cnt >= 5 else 0.0
                _LAN_FAILS[cip] = (0 if cnt >= 5 else cnt, blocked_until)
        return ok

    server.Handler._lan_gate = v27_lan_gate

    # 7. 扩展 HTTP 路由：GET /api/audit 结构化增强 + POST /api/upgrade/upload (#23) + POST /api/selfcheck (#06) + 局域网 prepare 路径保护 (#25)
    orig_do_GET = server.Handler.do_GET
    orig_do_POST = server.Handler.do_POST

    def v27_do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        if p == "/api/camera/frame":
            if not self._lan_gate():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            host = (qs.get("host") or [""])[0]
            if not _is_allowed_camera_host(host):
                self._json({"ok": False, "error": f"出于安全限制，镜头代理拒绝访问非私网地址：{host}"}, 403)
                return
            return orig_do_GET(self)
        if p == "/api/audit":
            if not self._lan_gate():
                return
            lines = []
            entries = []
            try:
                if os.path.exists(server.AUDIT_LOG):
                    with open(server.AUDIT_LOG, "r", encoding="utf-8", errors="replace") as fh:
                        lines = [ln.strip() for ln in fh.readlines()[-100:] if ln.strip()]
                    for ln in reversed(lines):
                        try:
                            entries.append(json.loads(ln))
                        except Exception:
                            entries.append({"ts": "", "kind": "raw", "host": "", "results": [{"key": "log", "ok": True, "msg": ln}]})
            except Exception:
                pass
            self._json({"lines": lines, "entries": entries})
            return
        return orig_do_GET(self)

    def v27_do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path

        # 增强 /api/camera/probe：支持 scene (head / bino_wrist / six_wrist) 前置探活与分级中文报错
        if p == "/api/camera/probe":
            if not self._lan_gate():
                return
            body = self._body()
            scene = (body.get("scene") or "head").strip().lower()
            raw_target = (body.get("target") or "").strip()
            raw_port = body.get("port")
            raw_path = (body.get("path") or "/").strip() or "/"
            ctx = server.camera_context()
            if scene in ("six_wrist", "bino_wrist"):
                raw_target = "192.168.60.1"
                raw_port = None
                raw_path = "/"
            if ctx.get("net_mode") == "none":
                res = _enrich_camera_probe_by_scene({"ok": False, "url": raw_target}, scene, raw_target, ctx)
                self._json(res, 200)
                return
            if scene in ("six_wrist", "bino_wrist") and ctx.get("net_mode") != "wrist_ap" and not ctx.get("has_wrist_if"):
                res = _enrich_camera_probe_by_scene({"ok": False, "url": "http://192.168.60.1/"}, scene, "192.168.60.1", ctx)
                self._json(res, 200)
                return
            try:
                res = server.camera_probe(raw_target, port=raw_port, path=raw_path)
            except Exception as exc:
                res = {"ok": False, "error": str(exc), "url": raw_target}
            res = _enrich_camera_probe_by_scene(res, scene, raw_target, ctx)
            self._json(res, 200)
            return

        # 新增双目腕部测试录制任务下发 / 停止 / 状态查询接口
        if p == "/api/wrist/bino_record":
            if not self._lan_gate():
                return
            body = self._body()
            ip = (body.get("ip") or "192.168.60.1").strip()
            pw = body.get("password") or ""
            action = (body.get("action") or "start").strip().lower()
            if action not in ("start", "stop", "status"):
                self._json({"ok": False, "error": "无效的录制动作"}, 400)
                return
            res = _bino_wrist_record_control(ip, pw, action=action)
            self._json(res, 200)
            return

        # #23 局域网/浏览器上传自定义升级包或 YOLO 模型（支持原始二进制流，上限 250MB）
        if p == "/api/upgrade/upload":
            if not self._lan_gate():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            kind = (qs.get("kind") or ["bino"])[0].strip().lower()
            if kind not in ("bino", "six", "yolo"):
                self._json({"error": "无效的安装类型"}, 400)
                return
            raw_name = (qs.get("filename") or [""])[0]
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(raw_name) or f"upload_{kind}.bin")
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                clen = 0
            if clen <= 0 or clen > 262_144_000:
                self._json({"error": "文件大小异常（需在 1B ~ 250MB 之间）"}, 400)
                return
            dest = os.path.join(_upload_dir(), f"{kind}_{int(time.time())}_{safe_name}")
            try:
                remaining = clen
                with open(dest, "wb") as fh:
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 131072))
                        if not chunk:
                            break
                        fh.write(chunk)
                        remaining -= len(chunk)
                if remaining != 0:
                    try:
                        os.remove(dest)
                    except Exception:
                        pass
                    self._json({"error": "文件上传未完整接收，请重试"}, 400)
                    return
                upgrade.configure(os.path.join(os.path.dirname(server.WEB_DIR), "upgrade"))
                pkg = upgrade.prepare(dest, target_kind=kind)
                _cleanup_old_uploads(kind, dest)
                self._json({"ok": True, "pkg": pkg})
            except Exception as exc:
                try:
                    if os.path.exists(dest):
                        os.remove(dest)
                except Exception:
                    pass
                self._json({"error": str(exc)}, 400)
            return

        # #24 镜头抓拍保存接口（Android 端落盘至“下载”，桌面/iPhone 浏览器端回退 blob 下载）
        if p == "/api/camera/snapshot":
            if not self._lan_gate():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            raw_name = (qs.get("filename") or ["cam_snapshot.png"])[0]
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(raw_name) or "cam_snapshot.png")
            if not safe_name.lower().endswith(".png"):
                safe_name += ".png"
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                clen = 0
            if clen <= 0 or clen > 20_971_520:
                self._json({"ok": False, "error": "截图大小异常"}, 400)
                return
            raw_png = self.rfile.read(clen)
            if not raw_png.startswith(b"\x89PNG\r\n\x1a\n"):
                self._json({"ok": False, "error": "仅支持 PNG 截图数据"}, 400)
                return
            # 仅安卓本机访问时调用原生 MediaStore 落盘，局域网协同浏览器回退到客户端本地下载
            if not getattr(self.server, "lan_token", None):
                try:
                    from java import jclass
                    native = jclass("com.orbbeccap.doctor.DoctorV27Native")
                    err = native.savePngFromPython(safe_name, raw_png)
                    if not err:
                        self._json({"ok": True, "saved_native": True, "filename": safe_name})
                        return
                except Exception:
                    pass
            self._json({"ok": True, "saved_native": False, "filename": safe_name})
            return

        # #06 设备官方自检脚本（postdeploy_check.sh）
        if p == "/api/selfcheck":
            if not self._lan_gate():
                return
            body = self._body()
            with_record = bool(body.get("record", False))
            with server.LOCK:
                c = server.STATE.get("client")
                diag = server.STATE.get("diag")
            if not c or not diag:
                self._json({"error": "请先连接设备完成体检"}, 400)
                return
            fam = (diag.device or {}).get("family", "orbbec")
            try:
                mode_label = "5s实录" if with_record else "只读"
                if fam == "cybercap2":
                    flag = "" if with_record else "--no-record"
                    cmd = f"if [ -x /usr/local/bin/postdeploy_check.sh ]; then /usr/local/bin/postdeploy_check.sh {flag} 2>&1; echo __EXIT=$?; else echo NO_SCRIPT; fi"
                elif fam == "cyberwrist":
                    mode_label = "标准自检"
                    cmd = "if [ -f /root/cyberwrist/scripts/postdeploy_check.sh ]; then sh /root/cyberwrist/scripts/postdeploy_check.sh 2>&1; echo __EXIT=$?; else echo NO_SCRIPT; fi"
                else:
                    self._json({"error": "当前设备类型暂不支持官方一键自检脚本"}, 400)
                    return
                out = _read_str(c, cmd, timeout=45 if with_record else 20)
                if "NO_SCRIPT" in out:
                    self._json({"error": "设备上未找到 postdeploy_check.sh 脚本"}, 404)
                    return
                m_ec = re.search(r"__EXIT=(\d+)", out)
                ec = int(m_ec.group(1)) if m_ec else 1
                clean_out = re.sub(r"__EXIT=\d+\s*$", "", out).strip()
                _append_audit_record("selfcheck", diag.host, [{"key": "postdeploy_check", "ok": ec == 0, "msg": f"mode={mode_label} exit={ec}"}])
                self._json({"ok": ec == 0, "exit_code": ec, "output": clean_out})
            except Exception as exc:
                self._json({"error": str(exc)}, 500)
            return

        # #25 局域网共享访问 /api/upgrade/prepare 限制只能加载自有目录文件
        if p == "/api/upgrade/prepare" and getattr(self.server, "lan_token", None):
            if not self._lan_gate():
                return
            body = self._body()
            fpath = (body.get("path") or "").strip()
            if not _is_safe_local_prepare_path(fpath):
                self._json({"error": "局域网模式下禁止指定任意手机路径，请直接使用「上传安装包」"}, 403)
                return
            try:
                upgrade.configure(os.path.join(os.path.dirname(server.WEB_DIR), "upgrade"))
                pkg = upgrade.prepare(fpath, target_kind=body.get("target_kind") or "bino")
                self._json({"ok": True, "pkg": pkg})
            except Exception as exc:
                self._json({"error": str(exc)}, 400)
            return

        return orig_do_POST(self)

    server.Handler.do_GET = v27_do_GET
    server.Handler.do_POST = v27_do_POST
