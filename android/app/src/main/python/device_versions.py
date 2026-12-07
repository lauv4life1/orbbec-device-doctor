"""Read installed OrbbecCap versions, including wrists behind the headset AP."""
import ipaddress
import json
import re
from concurrent.futures import ThreadPoolExecutor

VERSION_CMD = r"""echo @@SN; head -c 129 /product/serial_number 2>/dev/null; echo
echo @@ROLE
awk '/^[[:space:]]*\[/{device=($0 ~ /^[[:space:]]*\[device\][[:space:]]*$/)}
device && /^[[:space:]]*type[[:space:]]*=/{sub(/^[^=]*=/,""); gsub(/[[:space:]]/,""); print; exit}' /product/factory/deviceinfo.ini 2>/dev/null
echo @@VER; readlink /customer/orbbeccap/current 2>/dev/null
echo @@MANIFEST; grep -m1 '"version"' /customer/orbbeccap/current/manifest.json 2>/dev/null
echo @@LEGACY_WRIST; head -c 128 /root/cyberwrist/VERSION 2>/dev/null; echo
echo @@LEGACY_HEAD; head -c 128 /var/lib/cyber-cap/ota/installed_version 2>/dev/null; echo
echo @@SD; grep -m1 ' /customer ' /proc/mounts 2>/dev/null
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

AP_CMD = r"""ip -4 addr show dev wlan1 2>/dev/null | awk '$1=="inet" {print "AP " $2; exit}'
R=/tmp/orbbeccap/apsta
export LD_LIBRARY_PATH=/customer/wifi${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
if [ -d "$R/ap_ctrl" ] && stations=$(/customer/wifi/wpa_cli -p "$R/ap_ctrl" -i wlan1 all_sta 2>/dev/null); then
    echo LISTED
    printf '%s\n' "$stations" | awk 'length($0)==17 {print "STA " tolower($0)}'
fi
awk 'NR>1 && $3=="0x2" && $6=="wlan1" {print "PEER " $1 " " tolower($4)}' /proc/net/arp
if [ -f "$R/leases" ] && command -v dumpleases >/dev/null 2>&1; then
    dumpleases -f "$R/leases" 2>/dev/null | awk 'NR>1 && $1 ~ /:/ {print "PEER " $2 " " tolower($1)}'
fi
echo END"""

ROLES = {"0": "head", "1": "left", "2": "right"}
VERSION = re.compile(r"v?(\d+\.\d+(?:\.\d+)*(?:[-+][A-Za-z0-9][A-Za-z0-9.+-]*)?)")


def _read(client, command):
    _, out, _ = client.exec_command(command, timeout=7)
    return out.read(16384).decode("utf-8", "replace")


def _identity(host, raw):
    pairs = re.split(r"^@@([A-Z_]+)[ \t]*(?:\r?\n|$)", raw, flags=re.M)[1:]
    sections = dict(zip(pairs[::2], pairs[1::2]))
    serial = sections.get("SN", "").strip()
    if ("END" not in sections or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", serial)
            or serial.lower() == "unknown" or not serial.strip("0")):
        raise RuntimeError("未能核验设备序列号")
    model = sections.get("ROLE", "").strip()
    role = ROLES.get(model, "unknown")
    manifest = re.search(r'"version"\s*:\s*"([^"]+)"', sections.get("MANIFEST", ""))
    current = sections.get("VER", "").strip().rstrip("/").rsplit("/", 1)[-1]
    legacy = sections.get("LEGACY_WRIST" if role in ("left", "right") else "LEGACY_HEAD", "").strip()
    version = next((m[1] for value in (manifest[1] if manifest else "", current, legacy)
                    if (m := VERSION.fullmatch(value))), "")
    active = VERSION.fullmatch(current)
    # Accept the active pointer only when the manifest agrees, or its version is absent.
    active_version = active[1] if active and (not manifest or version == active[1]) else ""
    return {"host": host, "serial": serial, "role": role, "model": model,
            "version": version, "active_version": active_version,
            "update_state": sections.get("UPDATE_STATE", "").strip(),
            "sd": sections.get("SD", "").strip(), "status": "read" if version else "unknown"}


def _candidates(raw):
    rows = [line.split() for line in raw.splitlines()]
    ap = next((row[1] for row in rows if len(row) == 2 and row[0] == "AP"), None)
    if rows[-1:] != [["END"]] or ap is None:
        return None
    iface = ipaddress.IPv4Interface(ap)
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
        if address in iface.network and address not in (iface.ip, iface.network.network_address,
                                                        iface.network.broadcast_address):
            peers[str(address)] = None
    return list(peers)[:12]


def _connect(host, password, port=22, sock=None):
    import paramiko

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=port, username="root", password=password, sock=sock,
                       timeout=5, banner_timeout=5, auth_timeout=5, look_for_keys=False, allow_agent=False)
        return client
    except Exception:
        client.close()
        raise


def read_versions(host, password, port=22, previous=(), expected_serial=''):
    with _connect(host, password, port) as head:
        target = _identity(host, _read(head, VERSION_CMD))
        if expected_serial and target["serial"] != expected_serial:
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
                    with _connect(ip, password, sock=channel) as peer:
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
        devices.extend({"role": role, "host": "", "serial": "", "version": "", "status": "missing"}
                       for role in ("left", "right") if role not in roles)
        devices[1:] = sorted(devices[1:], key=lambda row: row["role"])
        return dict(target, devices=devices, version_warning=warning)
