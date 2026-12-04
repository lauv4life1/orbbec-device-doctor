#!/usr/bin/env python3
# OrbbecCap read-only field diagnostics.
# Device side only runs cat/ls/ps/df/grep/readlink/provision_identity --verify.
# It never writes files, never injects keys, never changes configuration.
import argparse
import ipaddress
import os
import re
import shutil
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import paramiko
except Exception as exc:
    print(f"[ERROR] paramiko unavailable: {exc}")
    sys.exit(2)

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HOSTS = ["192.168.50.1", "192.168.60.1"]
TIMEOUTS = dict(timeout=20, banner_timeout=20, auth_timeout=20)


def log(msg):
    print(msg, flush=True)


def dec(raw):
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "replace")


def local_ipv4s():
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
    return sorted(ip for ip in ips if not ip.startswith(("127.", "169.254.")))


def probe_banner(ip, port=22, timeout=0.7):
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.settimeout(1.0)
        try:
            banner = s.recv(64)
        except Exception:
            banner = b""
        s.close()
        return banner
    except Exception:
        return None


def scan_ssh_hosts(ips):
    found = []
    for ip in ips:
        try:
            net = ipaddress.ip_network(ip + "/24", strict=False)
        except Exception:
            continue
        hosts = [str(h) for h in net.hosts()]
        log(f"[SCAN] {net} tcp/22 ...")
        with ThreadPoolExecutor(max_workers=96) as ex:
            results = list(ex.map(lambda h: (h, probe_banner(h)), hosts))
        for h, banner in results:
            if banner and banner.startswith(b"SSH-2.0"):
                found.append(h)
                log(f"[FOUND] {h} {banner.decode('ascii', 'replace').strip()}")
    return found


def connect_with_retry(host, port, user, password, tries=3):
    last = None
    for i in range(1, tries + 1):
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            log(f"[SSH] {host}:{port} try {i}/{tries}")
            c.connect(host, port=port, username=user, password=password,
                      look_for_keys=False, allow_agent=False, **TIMEOUTS)
            return c
        except paramiko.AuthenticationException:
            c.close()
            raise
        except Exception as exc:
            last = exc
            c.close()
            log(f"[SSH] {type(exc).__name__}: {exc}")
            if i < tries:
                time.sleep(3)
    raise last


def exec_read(c, cmd, timeout=30):
    stdin, out, err = c.exec_command(cmd, timeout=timeout)
    return dec(out.read()), dec(err.read()).strip()


def validate_device(c):
    out, _ = exec_read(c, "cat /product/serial_number 2>/dev/null; "
                          "readlink /customer/orbbeccap/current 2>/dev/null")
    return bool(out.strip())


def discover(user, password):
    for h in DEFAULT_HOSTS:
        if probe_banner(h, timeout=1.0):
            log(f"[FOUND] ap gateway {h}")
            try:
                c = connect_with_retry(h, 22, user, password, tries=2)
                c.close()
                return h
            except paramiko.AuthenticationException:
                log(f"[WARN] {h} password rejected")
            except Exception as exc:
                log(f"[WARN] {h} {type(exc).__name__}")
    for h in scan_ssh_hosts(local_ipv4s()):
        try:
            c = connect_with_retry(h, 22, user, password, tries=1)
        except Exception:
            continue
        ok = validate_device(c)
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


def collect(c):
    base = {}
    devdir, _ = exec_read(c, "for d in /customer/orbbeccap /customer/cyber-cap /customer/cyber-wrist; "
                             "do [ -d \"$d\" ] && { echo \"$d\"; break; }; done")
    D = devdir.strip() or "/customer/orbbeccap"
    base["devdir"] = D

    cmds = {
        "SYS": "uname -a; echo uptime: $(cat /proc/uptime); echo loadavg: $(cat /proc/loadavg); "
               "echo date: $(date); echo tainted: $(cat /proc/sys/kernel/tainted)",
        "PRODUCT": "echo serial: $(cat /product/serial_number 2>/dev/null); "
                   "cat /product/factory/deviceinfo.ini 2>/dev/null; ls -l /product 2>&1",
        "LABEL": "ORBBECCAP_DIR='%s' ORBBECCAP_ID_READER='%s/current/scripts/identity_field.awk' "
                 "sh -c '. \"$1/current/scripts/_lib.sh\"; device_label' _ '%s' 2>&1" % (D, D, D),
        "IDENT": "ROLE=$(awk -F= '/^\\[device\\]/{f=1} f&&/^[ \\t]*type[ \\t]*=/{gsub(/[ \\t]/,\"\",$2);print $2;exit}' "
                 "/product/factory/deviceinfo.ini 2>/dev/null); "
                 "case \"$ROLE\" in 0) ID=/customer/cyber-cap/device_id.json;; 1|2) ID=/customer/cyber-wrist/device_id.json;; *) ID=;; esac; "
                 "[ -n \"$ID\" ] && sh '%s/current/scripts/provision_identity.sh' --verify --file \"$ID\" 2>&1 || echo 'identity file not resolved'" % D,
        "VERSION": "echo current: $(readlink '%s/current' 2>/dev/null); "
                   "grep -m1 '\"version\"' '%s/current/manifest.json' 2>/dev/null; "
                   "echo install_failures: $([ -s '%s/state/install_failures' ] && echo present || echo absent); "
                   "[ -s '%s/state/install_failures' ] && cat '%s/state/install_failures'; "
                   "echo reboot_required: $([ -s '%s/state/reboot_required' ] && echo present || echo absent); "
                   "[ -s '%s/state/reboot_required' ] && cat '%s/state/reboot_required'; "
                   "ls -l '%s/state' 2>&1" % (D, D, D, D, D, D, D, D, D),
        "PROC": "ps w 2>/dev/null | grep -E 'orbbeccap|ego_capd|observiced|observice|capd_supervise|ble_supervise' | grep -v grep",
        "AUDIODEV": "cat /proc/asound/cards 2>&1; echo ---; ls -l /dev/snd 2>&1; echo ---; "
                    "echo pcm0p: $(cat /proc/asound/card0/pcm0p/sub0/status 2>&1); "
                    "echo pcm0c: $(cat /proc/asound/card0/pcm0c/sub0/status 2>&1)",
        "MODULES": ("lsmod 2>/dev/null | grep -E 'orbbec|snd|codec'; echo ---; "
                    "for m in orbbec_pcm_ampfix orbbec_frameclock orbbec_imuclock; do "
                    'echo "$m loaded=$([ -d /sys/module/$m ] && echo yes || echo no) '
                    'src=$(cat /sys/module/$m/srcversion 2>/dev/null) '
                    'pkg=$(cat "' + D + '/current/modules/$m.srcversion" 2>/dev/null)"; done'),
        "CONFIG": "cat '%s/device_config.json' 2>&1" % D,
        "MUTE": "ls -l /tmp/orbbeccap/buzzer_mute 2>&1; echo ---; "
                "grep -l 'ORBBECCAP_BUZZER_MUTE=1' /proc/[0-9]*/environ 2>/dev/null | tr '\\n' ' '",
        "PLAYBACK": "grep '放音' /tmp/orbbeccap/ego_capd.log 2>/dev/null | tail -n 8; echo ---; "
                    "ls -l /tmp/orbbeccap/ip_announced /tmp/orbbeccap/capd_prompt_0.wav 2>&1",
        "SOUNDFILES": "echo current_sounds: $(ls '%s/current/sounds' 2>/dev/null | wc -l); "
                      "ls -ld '%s/sounds' 2>&1" % (D, D),
        "RECSTATE": ("echo recording_active: $([ -f /tmp/orbbeccap/recording.active ] && echo present || echo absent); "
                     "echo selfcheck_active: $([ -f /tmp/orbbeccap/selfcheck.active ] && echo present || echo absent); "
                     "echo rec_key_pending: $([ -f /tmp/orbbeccap/rec_key.start_pending ] && echo present || echo absent); "
                     "echo capd_sock: $([ -S /tmp/orbbeccap-run/capd.sock ] && echo present || echo absent); "
                     "echo time_synced: $([ -f /tmp/orbbeccap/time_synced ] && echo present || echo absent); echo ---; "
                     "ls -l '%s/state' 2>&1") % D,
        "SD": "mount 2>/dev/null | grep -iE 'sdcard|mmc|vfat|exfat'; echo ---; "
              "df -h /mnt/sdcard 2>&1; echo ---; ls -ld /mnt/sdcard /mnt/sdcard/datacollect "
              "/mnt/sdcard/datacollect/videos 2>&1",
        "RECLOG": "tail -n 60 /tmp/orbbeccap/logspool/record%video_recording.log 2>&1; echo ---; "
                  "tail -n 30 /tmp/orbbeccap/logspool/hardware%hardware_interface.log 2>&1",
        "DMESG": "dmesg 2>/dev/null | grep -iE 'asoc|codec|i2s|wm8|es8|amp|snd|pcm|speaker|audio' | tail -n 80; "
                 "echo ---; dmesg 2>/dev/null | tail -n 20",
        "CAPDLOG": "tail -n 120 /tmp/orbbeccap/ego_capd.log 2>&1; echo ---; "
                   "tail -n 60 /tmp/orbbeccap/capd_supervise.log 2>&1",
        "RES": "head -n 5 /proc/meminfo; echo ---; df -k /customer /tmp 2>&1; echo ---; "
               "ls -l /dev/mmcblk* 2>&1 | head",
        "NET": "ip -4 addr 2>&1; echo ---; ip route 2>&1",
        "CLOCK": ("date; echo ---; "
                  "echo time_synced: $([ -f /tmp/orbbeccap/time_synced ] && echo present || echo absent); echo ---; "
                  "cat /tmp/orbbeccap/time_synced 2>/dev/null"),
    }
    sections = {}
    for key, cmd in cmds.items():
        out, err = exec_read(c, cmd, timeout=30)
        sections[key] = out + (("\n[stderr] " + err) if err else "")
    return D, sections


def parse_modules(text):
    out = {}
    for m in ("orbbec_pcm_ampfix", "orbbec_frameclock", "orbbec_imuclock"):
        b = re.search(r"%s loaded=(\w+) src=(\S*) pkg=(\S*)" % m, text)
        out[m] = (b.group(1) == "yes", b.group(2), b.group(3)) if b else (False, "", "")
    return out


def build_report(host, D, sec):
    sys_sec = sec.get("SYS", "")
    prod = sec.get("PRODUCT", "")
    label = sec.get("LABEL", "").strip()
    ident = sec.get("IDENT", "")
    ver = sec.get("VERSION", "")
    proc = sec.get("PROC", "")
    audio = sec.get("AUDIODEV", "")
    mods = sec.get("MODULES", "")
    cfg = sec.get("CONFIG", "")
    mute = sec.get("MUTE", "")
    playback = sec.get("PLAYBACK", "")
    soundfiles = sec.get("SOUNDFILES", "")
    recstate = sec.get("RECSTATE", "")
    sd = sec.get("SD", "")
    reclog = sec.get("RECLOG", "")
    dmesg = sec.get("DMESG", "")
    capd = sec.get("CAPDLOG", "")
    res = sec.get("RES", "")
    net = sec.get("NET", "")
    clock = sec.get("CLOCK", "")

    serial = grab(prod, r"^serial:\s*(.+)$")
    role_m = re.search(r"^\s*type\s*=\s*([012])\s*$", prod, re.MULTILINE)
    role = role_m.group(1) if role_m else ""
    role_name = {"0": "头戴", "1": "左腕", "2": "右腕"}.get(role, "未知")
    current = grab(ver, r"^current:\s*(.+)$")
    manifest = grab(ver, r'^manifest:\s*"version":\s*"([^"]+)"')
    install_fail = grab(ver, r"^install_failures:\s*(\w+)")
    reboot_req = grab(ver, r"^reboot_required:\s*(\w+)")
    uptime = grab(sys_sec, r"^uptime:\s*(.+)$")
    load = grab(sys_sec, r"^loadavg:\s*(.+)$")
    tainted = grab(sys_sec, r"^tainted:\s*(\d+)")
    now = grab(sys_sec, r"^date:\s*(.+)$")

    modules = parse_modules(mods)
    ampfix_ok, amp_src, amp_pkg = modules["orbbec_pcm_ampfix"]
    frame_ok, frame_src, frame_pkg = modules["orbbec_frameclock"]
    imu_ok, imu_src, imu_pkg = modules["orbbec_imuclock"]

    capd_running = bool(re.search(r"(^|\s|/)ego_capd(\s|$)", proc))
    obs_running = bool(re.search(r"(^|\s)(observiced|observice)(\s|$)", proc))
    snd_ok = "controlC0" in audio
    pcm_out = grab(audio, r"^pcm0p:\s*(.+)$")
    pcm_in = grab(audio, r"^pcm0c:\s*(.+)$")

    mute_flag = bool(re.search(r"^.*buzzer_mute", mute, re.MULTILINE)) and \
        "No such file" not in mute and "can't access" not in mute

    play_cmd = parse_cfg(cfg, "play_command")
    sound_dir = parse_cfg(cfg, "sound_dir") or grab(cfg, r'"sound_dir"\s*:\s*"([^"]*)"')
    out_dir = parse_cfg(cfg, "output_dir")
    need_task = parse_cfg_bool(cfg, "require_task_id_before_start")
    sd_mount_cfg = parse_cfg(cfg, "sd_mount")

    sd_mounted = bool(re.search(r"/mnt/sdcard", sd)) and "can't find mount point" not in sd
    sd_free = grab(sd, r"(\d+(?:\.\d+)?[MG])\s+\d+%\s+/mnt/sdcard")
    sd_line = ""
    for line in sd.splitlines():
        s = line.strip()
        if "/mnt/sdcard" in s and not s.startswith(("df:", "ls:", "mount:")) and "No such file" not in s:
            sd_line = s
            break

    cust_free_kb = 0
    m = re.search(r"\S+\s+\d+\s+\d+\s+(\d+)\s+\d+%\s+/customer", res)
    if m:
        cust_free_kb = int(m.group(1))

    plays = re.findall(r"放音\s+id=(\d+)\s+(\S+?wav)\s*→\s*(-?\d+)", playback)
    sound_count = grab(soundfiles, r"^current_sounds:\s*(\d+)")
    last_play = plays[-1] if plays else None
    play_rc = int(last_play[2]) if last_play else None
    last_play_file = os.path.basename(last_play[1]) if last_play else ""

    recording_active = grab(recstate, r"^recording_active:\s*(\w+)") == "present"
    capd_sock = grab(recstate, r"^capd_sock:\s*(\w+)") == "present"
    time_synced = grab(recstate, r"^time_synced:\s*(\w+)") == "present"
    rec_key_pending = grab(recstate, r"^rec_key_pending:\s*(\w+)") == "present"
    year_ok = False
    ym = re.search(r"\b(20\d\d)-\d\d-\d\d", now)
    if ym:
        year_ok = int(ym.group(1)) >= 2024

    audio_dmesg_err = bool(re.search(r"(fail|error|timeout|unable|denied|EPROBE_DEFER|error -?\d+)",
                                     dmesg, re.IGNORECASE))
    capd_err = bool(re.search(r"(error|fail|unable|denied|no such)", capd, re.IGNORECASE))
    main_app = "/bin/orbbeccap " in proc
    client_connected = main_app and capd_sock

    verdict_sound = ""
    sound_advice = []
    if not capd_running:
        verdict_sound = "ego_capd 未运行，放音和录音都不可用。"
    elif play_cmd:
        verdict_sound = "device_config 配置了外部播放命令，EGO 没有 aplay，提示音会失败。"
    elif play_rc is not None and play_rc == 0:
        verdict_sound = (f"最近一次放音调用成功（{last_play_file}，返回 0）。软件放音链路正常；"
                         "若现场仍然无声，优先查喇叭/功放/排线硬件。")
    elif play_rc is not None and play_rc != 0:
        verdict_sound = f"最近一次放音返回 {play_rc}，MI_AO 放音失败。"
    else:
        verdict_sound = "日志中没有放音记录，尚未验证放音；需要有人按一次录制键再看（本工具不按键）。"

    if mute_flag:
        sound_advice.append("存在全局静音标记 /tmp/orbbeccap/buzzer_mute：会挡提示音（不影响录音）；"
                            "确认后可执行 buzzer_mute.sh off")
    if play_cmd:
        sound_advice.append('把 device_config.json 的 "play_command" 置空，恢复内置 MI_AO 播放')
    if not ampfix_ok:
        sound_advice.append("功放修复模块未加载：先完整断电重启；仍不行重跑 install.sh")
    if play_rc == 0 and not mute_flag and not play_cmd:
        sound_advice.append("放音调用已成功但仍无声：检查喇叭连接器/功放供电/排线，按硬件故障处理")

    verdict_record = ""
    record_advice = []
    if not capd_running:
        verdict_record = "ego_capd 未运行，录制不可用。"
    elif not sd_mounted:
        verdict_record = "未检测到 SD 卡（/mnt/sdcard 未挂载），录制必然不可用。这是当前设备不录制的直接原因。"
        record_advice.append("插入 exFAT 格式 SD 卡，确认 /mnt/sdcard 挂载后再测")
    elif recording_active:
        verdict_record = "设备当前正在录制，先停止录制再检查。"
    elif need_task:
        verdict_record = "设备配置为录制前必须有任务 ID（require_task_id_before_start=true）；未下发任务时按键只会播报 err_taskid。"
        record_advice.append("按业务流程先下发任务 ID；或由研发评估是否关闭该要求（不要现场私改）")
    elif not year_ok:
        verdict_record = "系统年份异常（<2024），应用会拒绝录制（时间戳不可信）。"
        record_advice.append("联网 NTP 校时后再测")
    else:
        verdict_record = "录制链路未见明显软件阻断；建议插卡后跑官方 5 秒自检。"
        record_advice.append("sh %s/current/scripts/postdeploy_check.sh --expect 0.4.7（会录 5 秒，需 SD）" % D)

    if not snd_ok:
        record_advice.append("声卡 /dev/snd/controlC0 缺失：查 dmesg codec/I2S probe 错误")
    if cust_free_kb and cust_free_kb < 20 * 1024:
        record_advice.append("customer 分区剩余不足 20 MB，安装/升级前先确认空间回收")
    if install_fail == "present":
        record_advice.append("存在 install_failures：按内容修复后重新部署")
    if reboot_req == "present":
        record_advice.append("存在 reboot_required：完整重启让驱动/脚本生效")

    lines = []
    lines.append("OrbbecCap 只读体检报告")
    lines.append("=" * 64)
    lines.append(f"目标设备 : {host}")
    lines.append(f"生成时间 : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"设备时间 : {now or '未知'}")
    lines.append(f"序列号   : {serial or '未读到'}")
    lines.append(f"设备编号 : {label or '未读到'}")
    lines.append(f"角色     : {role or '未知'}（{role_name}）")
    lines.append(f"安装目录 : {D}")
    lines.append(f"当前版本 : {current or '未读到'}" + (f"（manifest {manifest}）" if manifest else ""))
    lines.append(f"运行时长 : {uptime or '未知'}")
    lines.append(f"负载     : {load or '未知'}")
    lines.append(f"内核污染 : {tainted or '未知'}")
    lines.append(f"身份校验 : {'通过' if 'verified' in ident.lower() or 'ok' in ident.lower() else (ident.strip()[:80] or '未执行')}")
    lines.append("")
    lines.append("一、放音结论")
    lines.append("-" * 64)
    lines.append(verdict_sound)
    lines.append("")
    lines.append("二、录制结论")
    lines.append("-" * 64)
    lines.append(verdict_record)
    lines.append("")
    lines.append("三、关键状态")
    lines.append("-" * 64)
    lines.append(f"  ego_capd 运行        : {'是' if capd_running else '否'}")
    lines.append(f"  observice/observiced : {'在运行（冲突）' if obs_running else '未运行'}")
    lines.append(f"  主程序与 capd 套接字 : {'正常' if client_connected else '否/未知'}")
    lines.append(f"  声卡 /dev/snd        : {'存在' if snd_ok else '缺失'}")
    lines.append(f"  PCM 播放/采集        : {pcm_out or '?'} / {pcm_in or '?'}")
    lines.append(f"  功放模块 ampfix      : {'已加载' if ampfix_ok else '未加载'}"
                 + (f"（运行 {amp_src}，包内 {amp_pkg or '?'}）" if ampfix_ok else ""))
    lines.append(f"  frameclock/imuclock  : {'OK' if frame_ok and imu_ok else '异常'}")
    lines.append(f"  全局静音标记         : {'存在' if mute_flag else '不存在'}")
    lines.append(f"  play_command         : {play_cmd or '空（正确，内置 MI_AO）'}")
    lines.append(f"  提示音文件           : {sound_count or '?'} 个（current/sounds）")
    lines.append(f"  sound_dir            : {sound_dir or '未配置'}")
    lines.append(f"  最近一次放音         : {last_play_file or '无记录'}"
                 + (f"（rc={play_rc}）" if play_rc is not None else ""))
    lines.append(f"  SD 卡挂载            : {'已挂载' if sd_mounted else '未挂载'}"
                 + (f"（{sd_line}）" if sd_line else ""))
    lines.append(f"  录制要求任务 ID      : {'是' if need_task else ('否' if need_task is False else '未知')}")
    lines.append(f"  当前正在录制         : {'是' if recording_active else '否'}")
    lines.append(f"  时间已同步           : {'是' if time_synced else '否'}")
    lines.append(f"  customer 剩余        : {cust_free_kb // 1024 if cust_free_kb else '?'} MB")
    lines.append(f"  install_failures     : {install_fail or '未知'}")
    lines.append(f"  reboot_required      : {reboot_req or '未知'}")
    lines.append("")
    advice = sound_advice + record_advice
    if advice:
        lines.append("四、修复建议（由你决定是否执行，本工具不执行）")
        lines.append("-" * 64)
        for a in advice:
            lines.append(f"  - {a}")
        lines.append("")
    lines.append("五、说明")
    lines.append("-" * 64)
    lines.append("  1) 本次采集全程只读：cat/ls/ps/df/grep/readlink，未按键、未建文件、未改配置。")
    lines.append("  2) 放音是否真实出声无法远程判定：报告只证明 MI_AO 调用是否成功，最终需现场人耳确认。")
    lines.append("  3) 不录制优先看 SD 卡和任务 ID；两项都满足后，再跑官方 5 秒验收。")
    lines.append("  4) 原始输出在 raw\\ 目录，可整包发回继续分析。")
    lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="OrbbecCap read-only health check")
    ap.add_argument("host", nargs="?", default="")
    ap.add_argument("--user", default=os.environ.get("CYBERSUIT_DEVICE_USER", "root"))
    ap.add_argument("--password", default=os.environ.get("ORBBECCAP_DEVICE_PASSWORD", "cyber2077"))
    ap.add_argument("--port", type=int, default=22)
    args = ap.parse_args()

    host = (args.host or "").strip()
    if not host:
        log("[DISCOVER] no IP given; probing gateways and local subnet ...")
        host = discover(args.user, args.password)
        if not host:
            log("[NOT FOUND] connect the PC to the device hotspot or pass the IP:")
            log("  head : SSID=OC..., psk cyber6688, gateway 192.168.50.1")
            log("  wrist: SSID=OWL.../OWR..., psk cyber6688, gateway 192.168.60.1")
            log("  usage: 设备体检.exe 192.168.50.1")
            return 2
        log(f"[DISCOVER] using {host}")

    try:
        c = connect_with_retry(host, args.port, args.user, args.password, tries=3)
    except paramiko.AuthenticationException:
        log("[FAIL] password rejected; set ORBBECCAP_DEVICE_PASSWORD if needed.")
        return 1
    except Exception as exc:
        log(f"[FAIL] {type(exc).__name__}: {exc}")
        return 1

    log("[READ] collecting read-only state ...")
    try:
        D, sec = collect(c)
    except Exception as exc:
        log(f"[FAIL] collect interrupted: {type(exc).__name__}: {exc}")
        c.close()
        return 1
    c.close()

    if not sec.get("SYS"):
        log("[FAIL] empty result")
        return 1

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_ip = host.replace(":", "-")
    outdir = os.path.join(HERE, "报告", f"{safe_ip}_{stamp}")
    rawdir = os.path.join(outdir, "raw")
    os.makedirs(rawdir, exist_ok=True)

    order = ["SYS", "PRODUCT", "LABEL", "IDENT", "VERSION", "PROC", "AUDIODEV", "MODULES",
             "CONFIG", "MUTE", "PLAYBACK", "SOUNDFILES", "RECSTATE", "SD", "RECLOG", "DMESG",
             "CAPDLOG", "RES", "NET", "CLOCK"]
    for i, key in enumerate(order, 1):
        with open(os.path.join(rawdir, f"{i:02d}_{key}.txt"), "w", encoding="utf-8") as fh:
            fh.write(sec.get(key, ""))

    report = build_report(host, D, sec)
    with open(os.path.join(outdir, "报告.txt"), "w", encoding="utf-8-sig") as fh:
        fh.write(report)
    log("")
    log(report)
    log("")
    log(f"[DONE] {outdir}")
    try:
        base = os.path.join(HERE, "报告", f"报告_{safe_ip}_{stamp}")
        shutil.make_archive(base, "zip", outdir)
        log(f"[ZIP] {base}.zip")
    except Exception as exc:
        log(f"[WARN] zip failed: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
