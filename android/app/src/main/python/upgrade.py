#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整机升级：在手机内复用供应商 deploy 引擎（scripts/host）。

供应商包是 Windows 壳 + 纯 Python 部署逻辑；这里直接调用其
deploy_launcher.py（binary 模式），按 ORBBEC_PROGRESS/1 协议收集进度。
只解压部署所需目录，不跑 runtime 目录里的 Windows 可执行文件。
"""
from functools import wraps
from ipaddress import IPv4Address

from device_versions import ROLES, read_versions

import hashlib
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import zipfile
from datetime import datetime

LOCK = threading.RLock()
PACKAGE_LOCK = threading.Lock()
UP = {
    "state": "idle",          # idle | running | done | partial | unconfirmed | error
    "phase": "",
    "log": [],
    "error": "",
    "result": None,
    "verification": None,    # Private evidence for rechecking the same run.
    "started": 0.0,
    "ended": 0.0,
    "pkg": None,              # {path, version, sha256, files, bytes}
    "host": "",
    "serial": "",
    "cur_version": "",
}

BASE_DIR = ""
KEEP_PREFIXES = ("scripts/host/", "scripts/config/", "scripts/device/")
KEEP_RELEASES = re.compile(
    r"^Releases/(?:orbbeccap-[^/]+-armhf\.tar\.gz|hand_bigin2\.img|RELEASE_NOTES_[^/]*\.md)$")
PACKAGE_RE = re.compile(r"^Releases/(orbbeccap-(.+)-armhf\.tar\.gz)$")
MAX_ZIP = 512 * 1024 * 1024
NESTED = []


def configure(base_dir):
    global BASE_DIR
    BASE_DIR = base_dir
    os.makedirs(BASE_DIR, exist_ok=True)


def _now():
    return datetime.now().strftime("%H:%M:%S")


def _log(msg):
    with LOCK:
        UP["log"].append("%s  %s" % (_now(), msg))
        if len(UP["log"]) > 400:
            del UP["log"][:-400]


def state_snapshot():
    with LOCK:
        data = {k: UP[k] for k in ("state", "phase", "log", "error", "result",
                                   "started", "ended", "pkg", "host", "serial", "cur_version")}
    data["elapsed"] = int((data["ended"] or time.time()) - data["started"]) if data["started"] else 0
    data["log"] = list(data["log"])
    return data


def reset_package():
    with LOCK:
        UP.update({"pkg": None, "state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})


def _safe_rel(name):
    name = name.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _zip_root(zf):
    for name in zf.namelist():
        norm = name.replace("\\", "/")
        if norm.endswith("scripts/host/deploy_launcher.py"):
            return norm[:-len("scripts/host/deploy_launcher.py")]
    return None


def _serialized_package_change(operation):
    @wraps(operation)
    def guarded(*args, **kwargs):
        with PACKAGE_LOCK:
            return operation(*args, **kwargs)
    return guarded


@_serialized_package_change
def prepare(zip_path):
    """解压供应商 zip 的部署必需部分；返回包摘要。"""
    if not BASE_DIR:
        raise RuntimeError("升级模块未初始化")
    with LOCK:
        if UP["state"] == "running":
            raise RuntimeError("升级正在进行，不能更换升级包")
    zip_path = os.path.abspath(zip_path or "")
    if not os.path.isfile(zip_path):
        raise RuntimeError("找不到升级包文件：%s" % zip_path)
    size = os.path.getsize(zip_path)
    if size <= 0 or size > MAX_ZIP:
        raise RuntimeError("升级包大小异常（%d 字节）" % size)

    free = shutil.disk_usage(BASE_DIR).free
    if free < 120 * 1024 * 1024:
        raise RuntimeError("手机存储不足，至少留 120MB 空间")

    sha = hashlib.sha256()
    with open(zip_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            sha.update(chunk)
    digest = sha.hexdigest()
    target = os.path.join(BASE_DIR, "pkg-" + digest[:12])
    staging = target + ".tmp"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)

    count = 0
    total = 0
    versions = set()
    try:
        with zipfile.ZipFile(zip_path) as zf:
            root = _zip_root(zf)
            if root is None:
                raise RuntimeError("不是完整的供应商升级包：缺少 scripts/host/deploy_launcher.py")
            required = {"scripts/host/deploy_launcher.py", "scripts/config/ssh-release.pub"}
            present = set()
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm = info.filename.replace("\\", "/")
                if not norm.startswith(root):
                    continue
                rel = _safe_rel(norm[len(root):])
                if not rel:
                    continue
                keep = rel.startswith(KEEP_PREFIXES) or KEEP_RELEASES.match(rel)
                if not keep:
                    continue
                if rel in required:
                    present.add(rel)
                m = PACKAGE_RE.match(rel)
                if m:
                    versions.add(m.group(2))
                dest = os.path.join(staging, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                count += 1
                total += info.file_size
            missing = required - present
            if missing:
                raise RuntimeError("升级包缺少文件：%s" % "、".join(sorted(missing)))
            if not versions:
                raise RuntimeError("升级包里没有 Releases/orbbeccap-*-armhf.tar.gz")
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    shutil.rmtree(target, ignore_errors=True)
    os.replace(staging, target)
    for name in os.listdir(BASE_DIR):
        if name.startswith("pkg-") and os.path.join(BASE_DIR, name) != target:
            shutil.rmtree(os.path.join(BASE_DIR, name), ignore_errors=True)

    report = _engine_dry_run(target)
    version = report.get("version") or sorted(versions, key=_version_key)[-1]
    pkg = {"path": target, "version": version, "sha256": digest,
           "files": count, "bytes": total, "source": "zip"}
    with LOCK:
        UP.update({"pkg": pkg, "state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("升级包已就绪：版本 %s，%d 个文件，%.1f MB，签名校验通过"
         % (version, count, total / 1048576.0))
    return pkg


def _asset_bridge():
    try:
        from java import jclass
        return jclass("com.orbbeccap.doctor.AssetExport")
    except Exception:
        return None


def bundled_info():
    """内置升级包是否可用（仅安卓 APK；Termux 返回不可用）。"""
    cls = _asset_bridge()
    if cls is None:
        return {"available": False, "version": ""}
    try:
        ver = str(cls.bundledVersion() or "").strip()
    except Exception:
        ver = ""
    return {"available": bool(ver), "version": ver}


@_serialized_package_change
def prepare_bundled():
    """使用 APK 内置的升级包（复制到私有目录后同样做签名校验）。"""
    if not BASE_DIR:
        raise RuntimeError("升级模块未初始化")
    with LOCK:
        if UP["state"] == "running":
            raise RuntimeError("升级正在进行，不能更换升级包")
    cls = _asset_bridge()
    if cls is None:
        raise RuntimeError("当前运行方式没有内置升级包，请手动选择 zip")
    path = str(cls.exportBundled() or "").strip()
    if not path or not os.path.isdir(path):
        raise RuntimeError("内置升级包释放失败，请手动选择 zip")
    return _adopt(path, "bundled")


def _adopt(pkg_dir, source):
    required = ("scripts/host/deploy_launcher.py", "scripts/config/ssh-release.pub")
    for rel in required:
        if not os.path.isfile(os.path.join(pkg_dir, *rel.split("/"))):
            raise RuntimeError("升级包不完整：缺少 %s" % rel)
    releases_dir = os.path.join(pkg_dir, "Releases")
    tarballs = []
    if os.path.isdir(releases_dir):
        tarballs = [os.path.join(releases_dir, n) for n in os.listdir(releases_dir)
                    if PACKAGE_RE.match("Releases/" + n)]
    if not tarballs:
        raise RuntimeError("升级包里没有 Releases/orbbeccap-*-armhf.tar.gz")

    sha = hashlib.sha256()
    with open(tarballs[0], "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            sha.update(chunk)
    count = total = 0
    for root, _, files in os.walk(pkg_dir):
        for name in files:
            count += 1
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass

    report = _engine_dry_run(pkg_dir)
    version = report.get("version")
    if not version:
        m = PACKAGE_RE.match("Releases/" + os.path.basename(tarballs[0]))
        version = m.group(2) if m else "未知"
    pkg = {"path": pkg_dir, "version": version, "sha256": sha.hexdigest(),
           "files": count, "bytes": total, "source": source}
    with LOCK:
        UP.update({"pkg": pkg, "state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("升级包已就绪：版本 %s，%d 个文件，%.1f MB，签名校验通过"
         % (version, count, total / 1048576.0))
    return pkg


def _engine_dry_run(pkg_dir):
    """调用厂商部署引擎做 --dry-run，验证签名与依赖可用（不接触设备）。"""
    host_dir = os.path.join(pkg_dir, "scripts", "host")
    if not os.path.isfile(os.path.join(host_dir, "deploy_launcher.py")):
        raise RuntimeError("升级包已损坏，请重新加载")
    _purge_vendor_modules()
    sys.path.insert(0, host_dir)
    buf = io.StringIO()
    old_cwd = os.getcwd()
    try:
        os.chdir(pkg_dir)
        with _redirect(buf):
            import deploy_launcher
            rc = deploy_launcher.main(["binary", "--host", "192.0.2.1", "--dry-run"])
        text = buf.getvalue()
        if rc:
            raise RuntimeError(text.strip() or "部署引擎自检失败")
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                if data.get("device_accessed") is False and isinstance(data.get("package"), dict):
                    return data["package"]
        raise RuntimeError("部署引擎自检没有返回包信息")
    except Exception as exc:
        msg = str(exc)
        if "Deployment FAILED" in msg:
            msg = msg.split("Deployment FAILED:", 1)[-1].strip()
        raise RuntimeError("升级包校验失败：%s" % msg)
    finally:
        os.chdir(old_cwd)


def _version_key(text):
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-+]", text)]


def _host_ip(host):
    try:
        return str(IPv4Address((host or "").strip()))
    except ValueError:
        raise RuntimeError("请填写完整 IPv4，例如 192.168.50.1") from None


def precheck(host, password, port=22, expected_serial=""):
    """Read versions without updating the active deployment's status."""
    host = _host_ip(host)
    previous = ()
    with LOCK:
        if expected_serial and host == UP["host"] and expected_serial == UP["serial"]:
            previous = (UP["result"] or {}).get("devices", ())
    info = read_versions(host, password, port, previous, expected_serial)
    return dict(info, readonly=True)


def _device_key(row):
    return row["role"], row["serial"]


def _readback_once(host, password, before):
    info = read_versions(host, password, previous=before, expected_serial=before[0]["serial"])
    if info["role"] != before[0]["role"]:
        raise RuntimeError("目标设备的角色已改变，请重新选择设备")
    return info["devices"], info.get("version_warning", "")


def _upgrade_result(check, devices, warning):
    """Keep observed firmware, validated install receipts and postchecks distinct."""
    before = {_device_key(row): row for row in check["before"] if row["serial"]}
    target = check["version"]
    error = check["engine_error"]
    rows = []
    statuses = {}
    for device in devices:
        row = dict(device)
        key = _device_key(row)
        prior = before.get(key)
        if prior is not None:
            installed = key in check["verified"]
            started = key in check["applied"]
            settled = row.get("update_state") == "settled"
            observed = row.get("active_version")
            if observed and observed != target:
                status = "old_version" if settled else "pending"
            elif installed:
                status = "verified"
            elif row.get("update_state") == "pending":
                status = "pending"
            elif (settled and observed == target and prior["version"] and prior["version"] != target
                  and (started or check["source"] != "bundled")):
                status = "version_updated"
            elif error and (started or check["source"] != "bundled"):
                status = "pending"
            elif error:
                status = "not_done"
            else:
                status = "verified"
            row["upgrade_status"] = status
            statuses[key] = status
        rows.append(row)

    outcomes = [statuses.get(key, "pending") for key in before]
    confirmed = sum(item in ("verified", "version_updated") for item in outcomes)
    if outcomes and confirmed == len(outcomes):
        state = "done"
        outcome = "updated" if error else "complete"
    elif confirmed:
        state = outcome = "partial"
    elif "pending" in outcomes:
        state = outcome = "unconfirmed"
    else:
        state = outcome = "error" if error or outcomes else "done"
    return state, {"ok": state == "done", "outcome": outcome, "host": check["host"],
                   "version": target, "devices": rows, "version_warning": warning,
                   "engine_error": error, "readback": True}


def _readback(password, check):
    before = check["before"]
    devices = [dict(row, version="", active_version="", update_state="", status="unreachable")
               if row["serial"] else row for row in before]
    warning = "暂时无法重新连接原设备，请恢复热点连接后复核。"
    delays = (0, 4, 8, 16) if not check["engine_error"] or check["applied"] or check["source"] != "bundled" else (0,)
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            devices, warning = _readback_once(check["host"], password, before)
        except Exception:
            continue
        target = check["version"]
        observed = {_device_key(row) for row in devices if row.get("active_version") == target
                    and row.get("update_state") == "settled"}
        expected = {_device_key(row) for row in before if row["serial"]}
        if expected <= observed:
            break
    return _upgrade_result(check, devices, warning)


def _publish_result(state, result):
    phases = {"done": "完成", "partial": "部分设备已更新", "unconfirmed": "待复核", "error": "失败"}
    UP.update({"state": state, "phase": phases[state], "error": result["engine_error"], "result": result})


def recheck(started, password):
    with LOCK:
        check = UP["verification"]
        if UP["state"] == "running" or not check or started != UP["started"] or not UP["result"]:
            raise RuntimeError("该次升级结果不可复核，请从当前设备重新读取版本")
        previous_result = UP["result"]
    try:
        devices, warning = _readback_once(check["host"], password, check["before"])
    except Exception as exc:
        raise RuntimeError("暂时无法连接原设备，请确认手机已重新连上设备网络后再试") from exc
    state, result = _upgrade_result(check, devices, warning)
    with LOCK:
        if check is not UP["verification"] or UP["state"] == "running" or not UP["result"]:
            raise RuntimeError("升级记录已变化，请查看最新结果")
        # A concurrent, newer recheck already published its readback.
        if UP["result"] is previous_result:
            _publish_result(state, result)
        return state_snapshot()


def _purge_vendor_modules():
    for name, mod in list(sys.modules.items()):
        path = getattr(mod, "__file__", None) or ""
        if BASE_DIR and os.path.abspath(path).startswith(os.path.abspath(BASE_DIR) + os.sep):
            sys.modules.pop(name, None)
        elif name in NESTED:
            sys.modules.pop(name, None)
    sys.path[:] = [p for p in sys.path
                   if not (BASE_DIR and os.path.abspath(p).startswith(os.path.abspath(BASE_DIR) + os.sep))]


class _Pipe(io.TextIOBase):
    def __init__(self):
        self.buf = ""
        self.failure = ""
        self.installation_events = {}

    def writable(self):
        return True

    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._line(line.replace("\r", ""))
        return len(s)

    def flush(self):
        if self.buf:
            line, self.buf = self.buf, ""
            self._line(line.replace("\r", ""))

    def _line(self, line):
        line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        if not line:
            return
        if line.startswith("ORBBEC_PROGRESS/1 "):
            try:
                rec = json.loads(line[len("ORBBEC_PROGRESS/1 "):])
            except Exception:
                return
            if not isinstance(rec, dict):
                return
            kind = rec.get("kind")
            if kind in ("apply_started", "install_verified"):
                self.installation_events.setdefault(kind, set()).add(
                    (str(rec.get("role")), str(rec.get("serial")), str(rec.get("version"))))
                return
            msg = str(rec.get("message") or "")
            seconds = int(rec.get("elapsed_seconds") or 0)
            with LOCK:
                UP["phase"] = msg + (("（已等待 %ds）" % seconds) if seconds else "")
            if kind == "stage":
                _log(msg)
            return
        if line.startswith("Deployment FAILED:"):
            self.failure = line.split(":", 1)[1].strip()
        _log(line)


@_serialized_package_change
def start(host, password, expected_serial="", expected_wrists=None):
    host = _host_ip(host)
    if expected_wrists is not None and (not isinstance(expected_wrists, list) or len(expected_wrists) > 12
            or any(not isinstance(sn, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sn) for sn in expected_wrists)):
        raise RuntimeError("腕部序列号列表无效，请重新读取设备版本")
    with LOCK:
        if UP["state"] == "running":
            raise RuntimeError("升级正在进行，请稍等")
        pkg = UP.get("pkg")
        if not pkg:
            raise RuntimeError("请先选择并加载升级包")
        UP.update({"state": "running", "phase": "核验目标及当前版本", "log": [], "error": "",
                   "result": None, "verification": None, "started": time.time(), "ended": 0.0, "host": host,
                   "serial": "", "cur_version": ""})
    threading.Thread(target=_run, args=(host, password, dict(pkg), expected_serial, expected_wrists), daemon=True).start()
    return {"started": True, "host": host}


def _run(host, password, pkg, expected_serial, expected_wrists):
    pkg_dir = pkg["path"]
    host_dir = os.path.join(pkg_dir, "scripts", "host")
    old_env = {k: os.environ.get(k) for k in ("ORBBEC_PROGRESS_PROTOCOL", "ORBBECCAP_DEVICE_PASSWORD")}
    old_cwd = os.getcwd()
    pipe = _Pipe()
    before = []
    error = ""
    attempted = False
    try:
        if not os.path.isfile(os.path.join(host_dir, "deploy_launcher.py")):
            raise RuntimeError("升级包已损坏，请重新加载")
        info = read_versions(host, password, expected_serial=expected_serial)
        before = info["devices"]
        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info["version"]})
        _purge_vendor_modules()
        sys.path.insert(0, host_dir)
        os.environ["ORBBEC_PROGRESS_PROTOCOL"] = "1"
        os.environ["ORBBECCAP_DEVICE_PASSWORD"] = password
        os.chdir(pkg_dir)
        _log("开始升级 %s，包版本 %s" % (host, pkg.get("version")))
        command = ["binary", "--host", host]
        if pkg.get("source") == "bundled":
            command.extend(["--expected-serial", info["serial"]])
            if info["role"] == "head":
                connected_wrists = {row["serial"] for row in before if row["role"] in ("left", "right") and row["serial"]}
                if expected_wrists is not None and set(expected_wrists) != connected_wrists:
                    raise RuntimeError("连接的腕部已变化，请刷新版本后重新确认")
                command.extend(["--expected-wrists", ",".join(sorted(connected_wrists))])
        with _redirect(pipe):
            import deploy_launcher
            attempted = True
            rc = deploy_launcher.main(command)
        pipe.flush()
        if rc:
            error = pipe.failure or ("部署引擎返回错误码 %s" % rc)
    except SystemExit as exc:
        error = (pipe.failure or "部署被中止（码 %s）" % exc.code) if exc.code else ""
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
    finally:
        pipe.flush()
        os.chdir(old_cwd)
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    if error:
        _log("部署引擎报告：" + error)
    version = pkg.get("version")
    check = None
    if attempted:
        def targets(event):
            return {(ROLES[role], sn) for role, sn, ver in pipe.installation_events.get(event, ())
                    if role in ROLES and ver == version}

        check = {"host": host, "version": version, "before": before, "source": pkg.get("source"),
                 "engine_error": error, "applied": targets("apply_started"), "verified": targets("install_verified")}
        with LOCK:
            UP["phase"] = "重新连接设备，复核安装结果"
        _log("正在重新连接头戴和腕部，复核安装结果")
        state, result = _readback(password, check)
        for row in result["devices"]:
            if row["serial"]:
                _log("%s %s：%s" % (row["role"], row["serial"], row["version"] or "未读到版本"))
    else:
        state = "error"
        result = {"ok": False, "outcome": "error", "host": host, "version": version, "devices": before,
                  "engine_error": error, "readback": False}
    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("安装结果：" + UP["phase"])


class _redirect:
    def __init__(self, pipe):
        self.pipe = pipe
        self.saved = None

    def __enter__(self):
        self.saved = (sys.stdout, sys.stderr)
        sys.stdout = self.pipe
        sys.stderr = self.pipe
        return self

    def __exit__(self, *exc):
        sys.stdout, sys.stderr = self.saved
        return False
