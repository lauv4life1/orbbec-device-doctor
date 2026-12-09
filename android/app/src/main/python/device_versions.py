"""Read installed OrbbecCap / CyberCap2 / CyberWrist versions, identity names, and linked wrists."""
import ipaddress
import json
import re
from concurrent.futures import ThreadPoolExecutor

from ssh_common import DEFAULT_PASSWORD, decode_text, open_ssh

VERSION_CMD = r"""echo @@SN; head -c 129 /product/serial_number 2>/dev/null; echo
echo @@CPU_SN; sed -n 's/^Serial[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo 2>/dev/null | head -1
tr -d '\000' < /sys/firmware/devicetree/base/serial-number 2>/dev/null; echo
tr -d '\000' < /proc/device-tree/serial-number 2>/dev/null; echo
echo @@COMPAT; tr '\000' ' ' < /proc/device-tree/compatible 2>/dev/null; echo
echo @@ROLE
awk '/^[[:space:]]*\[/{device=($0 ~ /^[[:space:]]*\[device\][[:space:]]*$/)}
device && /^[[:space:]]*type[[:space:]]*=/{sub(/^[^=]*=/,""); gsub(/[[:space:]]/,""); print; exit}' /product/factory/deviceinfo.ini 2>/dev/null
echo @@IDFILE
for f in /etc/cyber-cap/device_id.json /customer/cyber-cap/device_id.json /etc/cyber-wrist/device_id.json /customer/cyber-wrist/device_id.json; do
    if [ -f "$f" ]; then
        echo "idfile=$f"
        head -c 65536 "$f" 2>/dev/null
        echo
        break
    fi
done
echo @@VER; readlink /customer/orbbeccap/current 2>/dev/null
echo @@MANIFEST; grep -m1 '"version"' /customer/orbbeccap/current/manifest.json 2>/dev/null
echo @@LEGACY_WRIST; head -c 128 /root/cyberwrist/VERSION 2>/dev/null; echo
echo @@LEGACY_HEAD; head -c 128 /var/lib/cyber-cap/ota/installed_version 2>/dev/null; echo
echo @@CYBERCAP_VER; head -c 128 /var/lib/cyber-cap/installed_version 2>/dev/null; echo
echo @@MODEL_SHA; sha256sum /var/lib/cyber-cap/ml_models/hand_yolo.rknn 2>/dev/null | cut -d' ' -f1
echo @@SD; grep -m1 ' /customer ' /proc/mounts 2>/dev/null; grep -m1 ' /data ' /proc/mounts 2>/dev/null
echo @@REBOOT_REQ; tr '\n' ',' < /run/cyber-cap/reboot-required 2>/dev/null | sed 's/,$//'; echo
echo @@UPDATE_STATE
state=settled
for flag in /customer/orbbeccap/ota/commit.pending /tmp/orbbeccap-run/ota_active.json /tmp/orbbeccap/ota_active.json /customer/orbbeccap/.ssh-install-transaction; do
    if [ -e "$flag" ] || [ -L "$flag" ]; then state=pending; break; fi
done
receipt=/customer/orbbeccap/state/ssh-boot-verification.json
if [ -f "$receipt" ] && [ ! -L "$receipt" ] &&
   grep -Eq '"state"[[:space:]]*:[[:space:]]*"awaiting_reboot"' "$receipt" 2>/dev/null; then
    state=pending
fi
echo "$state"
echo @@END"""

AP_CMD = r"""ip -4 addr show dev wlan1 2>/dev/null | awk '$1=="inet" {print "AP wlan1 " $2; exit}'
ip -4 addr show dev ap0 2>/dev/null | awk '$1=="inet" {print "AP ap0 " $2; exit}'
R=/tmp/orbbeccap/apsta
export LD_LIBRARY_PATH=/customer/wifi${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
if [ -d "$R/ap_ctrl" ] && stations=$(/customer/wifi/wpa_cli -p "$R/ap_ctrl" -i wlan1 all_sta 2>/dev/null); then
    echo LISTED
    printf '%s\n' "$stations" | awk 'length($0)==17 {print "STA " tolower($0)}'
fi
IW=$(command -v iw 2>/dev/null || true)
[ -x "$IW" ] || for p in /usr/sbin/iw /sbin/iw; do [ -x "$p" ] && IW=$p && break; done
if [ -x "$IW" ] && ap0_sta=$("$IW" dev ap0 station dump 2>/dev/null); then
    echo LISTED
    printf '%s\n' "$ap0_sta" | awk '$1=="Station" {print "STA " tolower($2)}'
fi
awk 'NR>1 && $3=="0x2" && ($6=="wlan1" || $6=="ap0") {print "PEER " $1 " " tolower($4)}' /proc/net/arp 2>/dev/null
if [ -f "$R/leases" ] && command -v dumpleases >/dev/null 2>&1; then
    dumpleases -f "$R/leases" 2>/dev/null | awk 'NR>1 && $1 ~ /:/ {print "PEER " $2 " " tolower($1)}'
fi
for lf in /var/lib/NetworkManager/dnsmasq-ap0.leases /tmp/orbbeccap/apsta/dnsmasq.leases /tmp/dnsmasq*.leases; do
    [ -r "$lf" ] || continue
    awk 'NF>=3 && $2 ~ /:/ {print "PEER " $3 " " tolower($2)}' "$lf" 2>/dev/null
done
echo END"""

ROLES = {"0": "head", "1": "left", "2": "right"}
VERSION = re.compile(r"v?(\d+\.\d+(?:\.\d+)*(?:[-+][A-Za-z0-9][A-Za-z0-9.+-]*)?)")


def _read(client, command):
    _, out, _ = client.exec_command(command, timeout=8)
    return decode_text(out.read(32768))


def _parse_idfile(block):
    text = (block or "").strip()
    if not text:
        return "", {}
    lines = text.splitlines()
    idfile = ""
    if lines and lines[0].startswith("idfile="):
        idfile = lines[0].split("=", 1)[1].strip()
        raw = "\n".join(lines[1:]).strip()
    else:
        raw = text
    ident = {}
    if raw:
        try:
            ident = json.loads(raw)
        except Exception:
            try:
                s, e = raw.find("{"), raw.rfind("}")
                if s != -1 and e > s:
                    ident = json.loads(raw[s:e + 1])
            except Exception:
                ident = {}
    if not isinstance(ident, dict):
        ident = {}
    return idfile, ident


def _identity(host, raw):
    pairs = re.split(r"^@@([A-Z_]+)[ \t]*(?:\r?\n|$)", raw, flags=re.M)[1:]
    sections = dict(zip(pairs[::2], pairs[1::2]))
    if "END" not in sections:
        raise RuntimeError("未能完整读取设备信息")
    board_sn = sections.get("SN", "").strip()
    cpu_lines = [line.strip() for line in sections.get("CPU_SN", "").splitlines() if line.strip()]
    cpu_sn = next(
        (s for s in cpu_lines if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", s) and s.lower() != "unknown" and s.strip("0")),
        "",
    )
    serial = board_sn or cpu_sn
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", serial) or serial.lower() == "unknown" or not serial.strip("0"):
        serial = ""

    compat = sections.get("COMPAT", "").lower()
    model = sections.get("ROLE", "").strip()
    idfile, ident = _parse_idfile(sections.get("IDFILE", ""))
    name = str(ident.get("readable_name") or "").strip()
    if not serial:
        file_sn = str(ident.get("serial_id") or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", file_sn) and file_sn.lower() != "unknown" and file_sn.strip("0"):
            serial = file_sn

    role = ROLES.get(model, "unknown")
    if role == "unknown":
        if "/etc/cyber-cap/" in idfile or "/customer/cyber-cap/" in idfile or "rk3576" in compat or name.upper().startswith(("CC", "OC")):
            role = "head"
        elif "rv1106" in compat or "/cyber-wrist/" in idfile or name.upper().startswith(("CWL", "OWL")):
            role = "left"
        elif name.upper().startswith(("CWR", "OWR")):
            role = "right"

    manifest = re.search(r'"version"\s*:\s*"([^"]+)"', sections.get("MANIFEST", ""))
    current = sections.get("VER", "").strip().rstrip("/").rsplit("/", 1)[-1]
    legacy_wrist = sections.get("LEGACY_WRIST", "").strip()
    legacy_head = sections.get("LEGACY_HEAD", "").strip()
    cybercap_ver = sections.get("CYBERCAP_VER", "").strip()

    if model in ("0", "1", "2"):
        family = "orbbec"
    elif "/etc/cyber-cap/" in idfile or legacy_head or cybercap_ver or "rk3576" in compat:
        family = "cybercap2"
    elif "rv1106" in compat:
        family = "cyberwrist"
    else:
        family = "unknown"

    candidates = (
        manifest[1] if manifest else "",
        current,
        legacy_wrist if role in ("left", "right") else "",
        legacy_head,
        cybercap_ver,
    )
    version = next((m[1] for value in candidates if value and (m := VERSION.fullmatch(value))), "")
    if not version and legacy_head:
        version = legacy_head.splitlines()[0].strip()[:40]
    if not version and cybercap_ver:
        version = cybercap_ver.splitlines()[0].strip()[:40]

    active = VERSION.fullmatch(current)
    if family == "cybercap2":
        active_version = version
    else:
        # Accept the active pointer only when the manifest agrees, or its version is absent.
        active_version = active[1] if active and (not manifest or version == active[1]) else ""

    return {
        "host": host,
        "serial": serial,
        "role": role,
        "model": model,
        "family": family,
        "name": name,
        "idfile": idfile,
        "version": version,
        "active_version": active_version,
        "model_sha": sections.get("MODEL_SHA", "").strip().lower(),
        "reboot_required": sections.get("REBOOT_REQ", "").strip(),
        "update_state": sections.get("UPDATE_STATE", "").strip(),
        "sd": sections.get("SD", "").strip(),
        "status": "read" if version else "unknown",
    }


def _candidates(raw):
    rows = [line.split() for line in raw.splitlines()]
    aps = [row for row in rows if len(row) == 3 and row[0] == "AP"]
    if rows[-1:] != [["END"]] or not aps:
        return None
    ifaces = []
    for row in aps:
        try:
            ifaces.append(ipaddress.IPv4Interface(row[2]))
        except ValueError:
            continue
    if not ifaces:
        return None
    stations = {row[1] for row in rows if len(row) == 2 and row[0] == "STA"}
    listed = ["LISTED"] in rows
    peers = {}
    for row in rows:
        if len(row) != 3 or row[0] != "PEER" or (listed and row[2] not in stations):
            continue
        try:
            address = ipaddress.IPv4Address(row[1])
        except ValueError:
            continue
        if any(address in iface.network and address not in (iface.ip, iface.network.network_address,
                                                            iface.network.broadcast_address)
               for iface in ifaces):
            peers[str(address)] = None
    return list(peers)[:12]


def _connect(host, password, port=22, sock=None, users=("root", "cat", "orbbec"), allow_factory=False):
    client, _user, _pw = open_ssh(
        host, password=password, port=port, users=users, allow_factory=allow_factory, sock=sock, timeout=5
    )
    return client


def read_versions(host, password, port=22, previous=(), expected_serial="", target_kind="bino"):
    pw = (password or "").strip() or DEFAULT_PASSWORD
    users = ("cat", "root", "orbbec") if target_kind in ("six", "yolo") else ("root", "cat", "orbbec")
    allow_factory = target_kind in ("six", "yolo")
    with _connect(host, pw, port, users=users, allow_factory=allow_factory) as head:
        target = _identity(host, _read(head, VERSION_CMD))
        if expected_serial and target["serial"] and target["serial"] != expected_serial:
            raise RuntimeError("设备序列号已变化，请重新选择设备")
        devices = [target]
        if target["role"] not in ("head", "unknown"):
            return dict(target, devices=devices)

        warning = ""
        try:
            hosts = _candidates(_read(head, AP_CMD))
        except (ValueError, OSError):
            hosts = None
        if target["role"] == "unknown" and hosts is None:
            return dict(target, devices=devices)
        if hosts is None:
            warning = "无法读取头戴热点的客户端列表。"
        previous_wrists = {row["host"]: row for row in previous
                           if row["host"] and row["serial"] and row["role"] in ("left", "right")}
        candidates = list(dict.fromkeys([*(hosts or []), *previous_wrists]))
        transport = head.get_transport()

        def probe(ip):
            try:
                with transport.open_channel("direct-tcpip", (ip, 22), ("127.0.0.1", 0), timeout=4) as channel:
                    with _connect(ip, pw, sock=channel, users=("root", "cat", "orbbec"), allow_factory=allow_factory) as peer:
                        return _identity(ip, _read(peer, VERSION_CMD))
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            for ip, row in zip(candidates, pool.map(probe, candidates)):
                if row is None and ip in (hosts or []):
                    warning = "部分热点客户端无法读取，请确认腕部在线。"
                if row and row["role"] in ("left", "right"):
                    devices.append(row)

        read_ids = {(row["role"], row["serial"]) for row in devices}
        for row in previous_wrists.values():
            if (row["role"], row["serial"]) not in read_ids:
                devices.append(dict(row, version="", active_version="", update_state="", status="unreachable"))
        roles = {row["role"] for row in devices}
        devices.extend({"role": role, "host": "", "serial": "", "name": "", "version": "", "status": "missing"}
                       for role in ("left", "right") if role not in roles)
        devices[1:] = sorted(devices[1:], key=lambda row: row["role"])
        return dict(target, devices=devices, version_warning=warning)
