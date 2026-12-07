#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整机升级与模型部署：
- 双目设备（OrbbecCap）：沿用供应商 scripts/host deploy_launcher.py（binary 模式 + ORBBEC_PROGRESS/1）。
- 六目设备（CyberCap2）：复用公共 Paramiko SSH/SFTP 层执行 manifest 验签、缓存上传与 payload/converge.sh。
- YOLO 模型（hand_yolo*.rknn）：复用公共 Paramiko SSH/SFTP 层上传至 /var/lib/cyber-cap/ml_models/hand_yolo.rknn 并热加载。
"""
from functools import wraps
from ipaddress import IPv4Address

from device_versions import ROLES, read_versions
from ssh_common import (
    DEFAULT_PASSWORD,
    exec_cmd,
    exec_stream,
    file_sha256,
    open_ssh,
    sftp_upload,
    sudo_script_cmd,
)

import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import sys
import tarfile
import threading
import time
import zipfile
from datetime import datetime

LOCK = threading.RLock()
PACKAGE_LOCK = threading.Lock()
TARGET_KINDS = ("bino", "six", "yolo")
UP = {
    "state": "idle",          # idle | running | done | partial | unconfirmed | error
    "phase": "",
    "log": [],
    "error": "",
    "result": None,
    "verification": None,    # Private evidence for rechecking the same run.
    "started": 0.0,
    "ended": 0.0,
    "target_kind": "bino",
    "pkg": None,              # Active package summary
    "pkgs": {"bino": None, "six": None, "yolo": None},
    "host": "",
    "serial": "",
    "cur_version": "",
}

BASE_DIR = ""
KEEP_PREFIXES = ("scripts/host/", "scripts/config/", "scripts/device/")
KEEP_RELEASES = re.compile(
    r"^Releases/(?:orbbeccap-[^/]+-armhf\.tar\.gz|hand_bigin2\.img|RELEASE_NOTES_[^/]*\.md)$")
PACKAGE_RE = re.compile(r"^Releases/(orbbeccap-(.+)-armhf\.tar\.gz)$")
SIX_TAR_RE = re.compile(r"^cyber-cap-(\d+\.\d+\.\d+)-aarch64\.tar\.gz$")
SIX_REQUIRED_BINS = (
    "video_recording",
    "hardware_interface",
    "health_monitor",
    "update_manager",
    "hand_inference",
    "clock_sync",
)
MAX_ZIP = 512 * 1024 * 1024
MAX_RKNN = 64 * 1024 * 1024
NESTED = []
REMOTE_MODEL_DST = "/var/lib/cyber-cap/ml_models/hand_yolo.rknn"
REMOTE_MODEL_SHA_DST = "/etc/cyber-cap/hand-model.sha256"
REMOTE_PKG_CACHE_DIR = "/var/lib/cyber-cap/deploy-cache"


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


def _normalize_kind(target_kind):
    kind = (target_kind or "bino").strip().lower()
    if kind not in TARGET_KINDS:
        raise RuntimeError("未知安装类型：%s" % target_kind)
    return kind


def _set_pkg(kind, pkg):
    UP["pkgs"][kind] = pkg
    UP["target_kind"] = kind
    UP["pkg"] = pkg


def state_snapshot():
    with LOCK:
        data = {k: UP[k] for k in ("state", "phase", "log", "error", "result",
                                   "started", "ended", "target_kind", "pkg", "host", "serial", "cur_version")}
        data["pkgs"] = dict(UP["pkgs"])
    data["elapsed"] = int((data["ended"] or time.time()) - data["started"]) if data["started"] else 0
    data["log"] = list(data["log"])
    return data


def reset_package(target_kind=None):
    with LOCK:
        if target_kind:
            kind = _normalize_kind(target_kind)
            UP["pkgs"][kind] = None
            if UP["target_kind"] == kind:
                UP["pkg"] = None
        else:
            UP["pkgs"] = {"bino": None, "six": None, "yolo": None}
            UP["pkg"] = None
        UP.update({"state": "idle", "phase": "", "log": [],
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


def _verify_six_tarball(tar_path):
    """Verify CyberCap2 release tarball structure, role=='CC', version, and per-file SHA-256."""
    if not os.path.isfile(tar_path):
        raise RuntimeError("找不到六目安装包：%s" % tar_path)
    fname = os.path.basename(tar_path)
    m = SIX_TAR_RE.match(fname)
    if not m:
        raise RuntimeError("六目包文件名需符合 cyber-cap-X.Y.Z-aarch64.tar.gz（当前：%s）" % fname)
    expected_ver = m.group(1)
    pkg_sha = file_sha256(tar_path)
    total_unpacked = 0
    members = {}
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            rel = member.name.lstrip("./")
            if not rel or rel == ".":
                continue
            if member.issym() or member.islnk():
                raise RuntimeError("六目安装包包含不安全符号链接：%s" % rel)
            safe = _safe_rel(rel)
            if not safe or safe != rel.rstrip("/"):
                raise RuntimeError("六目安装包包含非法路径：%s" % rel)
            if member.isfile():
                members[safe] = member
                total_unpacked += member.size

        if "manifest.json" not in members:
            raise RuntimeError("六目安装包缺少 manifest.json")
        if "payload/converge.sh" not in members:
            raise RuntimeError("六目安装包缺少 payload/converge.sh")
        for b in SIX_REQUIRED_BINS:
            if "bin/" + b not in members:
                raise RuntimeError("六目安装包缺少核心二进制：bin/%s" % b)

        manifest_raw = tf.extractfile(members["manifest.json"]).read().decode("utf-8")
        manifest = json.loads(manifest_raw)
        if not isinstance(manifest, dict):
            raise RuntimeError("manifest.json 格式无效")
        m_ver = str(manifest.get("version") or "").strip()
        if m_ver != expected_ver:
            raise RuntimeError("manifest 版本(%s)与文件名版本(%s)不一致" % (m_ver, expected_ver))
        m_role = str(manifest.get("role") or "").strip()
        if m_role != "CC":
            raise RuntimeError("安装包角色(%s)不是六目设备(CC)" % m_role)
        files = manifest.get("files")
        if not isinstance(files, dict) or not files:
            raise RuntimeError("manifest.json 文件列表为空")

        for rel, want_sha in files.items():
            if rel not in members:
                raise RuntimeError("manifest 声明的文件缺失：%s" % rel)
            want = str(want_sha).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", want):
                raise RuntimeError("manifest 中 %s 的摘要无效" % rel)
            h = hashlib.sha256()
            fh = tf.extractfile(members[rel])
            for chunk in iter(lambda: fh.read(262144), b""):
                h.update(chunk)
            got = h.hexdigest().lower()
            if got != want:
                raise RuntimeError("六目包校验失败：%s SHA-256 不匹配" % rel)

        model_sha = ""
        if "payload/config/hand-model.sha256" in members:
            model_sha = tf.extractfile(members["payload/config/hand-model.sha256"]).read().decode("ascii", "replace").strip().lower()

    return {
        "path": tar_path,
        "target_kind": "six",
        "version": expected_ver,
        "sha256": pkg_sha,
        "model_sha": model_sha,
        "files": len(members),
        "bytes": os.path.getsize(tar_path),
        "unpacked_bytes": total_unpacked,
        "filename": fname,
    }


def _verify_yolo_model(model_path, expected_sha=""):
    if not os.path.isfile(model_path):
        raise RuntimeError("找不到 YOLO 模型文件：%s" % model_path)
    fname = os.path.basename(model_path)
    if fname.lower().endswith(".pt"):
        raise RuntimeError("hand_yolo.pt 为 PyTorch 源权重，设备端无法直接运行；请导入转换后的 .rknn 模型文件")
    if not fname.lower().endswith(".rknn"):
        raise RuntimeError("YOLO 模型必须是 .rknn 文件（当前：%s）" % fname)
    size = os.path.getsize(model_path)
    if size <= 1024 or size > MAX_RKNN:
        raise RuntimeError("YOLO 模型文件大小异常（%d 字节）" % size)
    digest = file_sha256(model_path)
    if expected_sha and digest != expected_sha.strip().lower():
        raise RuntimeError("内置 YOLO 模型 SHA-256 校验失败")
    ver_label = fname.rsplit(".", 1)[0]
    m = re.search(r"(\d+x\d+)", fname, re.I)
    if m:
        ver_label = m.group(1)
    return {
        "path": model_path,
        "target_kind": "yolo",
        "version": ver_label,
        "sha256": digest,
        "model_sha": digest,
        "files": 1,
        "bytes": size,
        "filename": fname,
    }


@_serialized_package_change
def prepare(file_path, target_kind="bino"):
    """解析并校验手动导入的升级包或 YOLO 模型；返回包摘要。"""
    kind = _normalize_kind(target_kind)
    if not BASE_DIR:
        raise RuntimeError("升级模块未初始化")
    with LOCK:
        if UP["state"] == "running":
            raise RuntimeError("升级正在进行，不能更换升级包")
    file_path = os.path.abspath(file_path or "")
    if not os.path.isfile(file_path):
        raise RuntimeError("找不到文件：%s" % file_path)
    size = os.path.getsize(file_path)
    if size <= 0 or size > MAX_ZIP:
        raise RuntimeError("文件大小异常（%d 字节）" % size)

    if kind == "six":
        return _prepare_six_file(file_path)
    if kind == "yolo":
        return _prepare_yolo_file(file_path)
    return _prepare_bino_zip(file_path)


def _prepare_bino_zip(zip_path):
    free = shutil.disk_usage(BASE_DIR).free
    if free < 120 * 1024 * 1024:
        raise RuntimeError("手机存储不足，至少留 120MB 空间")

    digest = file_sha256(zip_path)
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
                raise RuntimeError("不是完整的双目升级包：缺少 scripts/host/deploy_launcher.py")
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
    pkg = {"path": target, "target_kind": "bino", "version": version, "sha256": digest,
           "files": count, "bytes": total, "source": "zip"}
    with LOCK:
        _set_pkg("bino", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("双目升级包已就绪：版本 %s，%d 个文件，%.1f MB，签名校验通过"
         % (version, count, total / 1048576.0))
    return pkg


def _prepare_six_file(src_path):
    free = shutil.disk_usage(BASE_DIR).free
    if free < 100 * 1024 * 1024:
        raise RuntimeError("手机存储不足，至少留 100MB 空间")

    digest = file_sha256(src_path)
    target = os.path.join(BASE_DIR, "six-" + digest[:12])
    staging = target + ".tmp"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)

    try:
        lower = src_path.lower()
        if lower.endswith(".tar.gz") or lower.endswith(".tgz"):
            dest = os.path.join(staging, os.path.basename(src_path))
            shutil.copy2(src_path, dest)
            tar_path = dest
        elif zipfile.is_zipfile(src_path):
            tar_path = ""
            with zipfile.ZipFile(src_path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    base = posixpath.basename(info.filename.replace("\\", "/"))
                    if SIX_TAR_RE.match(base):
                        dest = os.path.join(staging, base)
                        with zf.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, 1024 * 1024)
                        tar_path = dest
                        break
            if not tar_path:
                raise RuntimeError("ZIP 中未找到 cyber-cap-X.Y.Z-aarch64.tar.gz")
        else:
            raise RuntimeError("请选择六目安装包（cyber-cap-X.Y.Z-aarch64.tar.gz 或包含该包的 ZIP）")

        pkg = _verify_six_tarball(tar_path)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    shutil.rmtree(target, ignore_errors=True)
    os.replace(staging, target)
    for name in os.listdir(BASE_DIR):
        if name.startswith("six-") and os.path.join(BASE_DIR, name) != target:
            shutil.rmtree(os.path.join(BASE_DIR, name), ignore_errors=True)

    pkg["path"] = os.path.join(target, pkg["filename"])
    pkg["dir"] = target
    pkg["source"] = "custom"
    with LOCK:
        _set_pkg("six", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("六目升级包已就绪：版本 %s，%d 个文件，%.1f MB，逐文件 SHA-256 校验通过"
         % (pkg["version"], pkg["files"], pkg["bytes"] / 1048576.0))
    return pkg


def _prepare_yolo_file(src_path):
    digest = file_sha256(src_path)
    target = os.path.join(BASE_DIR, "yolo-" + digest[:12])
    staging = target + ".tmp"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)

    try:
        lower = src_path.lower()
        if lower.endswith(".pt"):
            raise RuntimeError("hand_yolo.pt 为 PyTorch 训练权重，不能直接装到设备；请选择 .rknn 模型文件")
        if lower.endswith(".rknn"):
            dest = os.path.join(staging, os.path.basename(src_path))
            shutil.copy2(src_path, dest)
            model_path = dest
        elif zipfile.is_zipfile(src_path):
            model_path = ""
            with zipfile.ZipFile(src_path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    base = posixpath.basename(info.filename.replace("\\", "/"))
                    if base.lower().endswith(".rknn"):
                        dest = os.path.join(staging, base)
                        with zf.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, 1024 * 1024)
                        model_path = dest
                        break
            if not model_path:
                raise RuntimeError("压缩包中未找到 .rknn 模型文件")
        else:
            raise RuntimeError("请选择 .rknn 格式的 YOLO 模型文件（或包含 .rknn 的 ZIP）")

        pkg = _verify_yolo_model(model_path)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    shutil.rmtree(target, ignore_errors=True)
    os.replace(staging, target)
    for name in os.listdir(BASE_DIR):
        if name.startswith("yolo-") and os.path.join(BASE_DIR, name) != target:
            shutil.rmtree(os.path.join(BASE_DIR, name), ignore_errors=True)

    pkg["path"] = os.path.join(target, pkg["filename"])
    pkg["dir"] = target
    pkg["source"] = "custom"
    with LOCK:
        _set_pkg("yolo", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("YOLO 模型已就绪：%s（%.1f MB，SHA-256 %s...）"
         % (pkg["filename"], pkg["bytes"] / 1048576.0, pkg["sha256"][:12]))
    return pkg


def _asset_bridge():
    try:
        from java import jclass
        return jclass("com.orbbeccap.doctor.AssetExport")
    except Exception:
        return None


def bundled_info():
    """返回双目、六目与 YOLO 内置包可用性及版本摘要。"""
    cls = _asset_bridge()
    if cls is None:
        empty = {"available": False, "version": ""}
        return {"available": False, "version": "", "bino": empty, "six": dict(empty), "yolo": dict(empty)}

    def _ver(asset_name):
        try:
            if asset_name == "upgrade_pkg":
                return str(cls.bundledVersion() or "").strip()
            return str(cls.bundledVersionFor(asset_name) or "").strip()
        except Exception:
            return ""

    bino_ver = _ver("upgrade_pkg")
    six_ver = _ver("upgrade_pkg_six")
    yolo_ver = _ver("yolo_pkg")
    return {
        "available": bool(bino_ver),
        "version": bino_ver,
        "bino": {"available": bool(bino_ver), "version": bino_ver},
        "six": {"available": bool(six_ver), "version": six_ver},
        "yolo": {"available": bool(yolo_ver), "version": yolo_ver},
    }


@_serialized_package_change
def prepare_bundled(target_kind="bino"):
    """释放并校验 APK 内置包（支持双目 / 六目 / YOLO）。"""
    kind = _normalize_kind(target_kind)
    if not BASE_DIR:
        raise RuntimeError("升级模块未初始化")
    with LOCK:
        if UP["state"] == "running":
            raise RuntimeError("升级正在进行，不能更换升级包")
    cls = _asset_bridge()
    if cls is None:
        raise RuntimeError("当前运行方式没有内置升级包，请手动选择文件")

    if kind == "bino":
        path = str(cls.exportBundled() or "").strip()
        if not path or not os.path.isdir(path):
            raise RuntimeError("内置双目升级包释放失败，请手动选择 ZIP")
        return _adopt(path, "bundled")

    if kind == "six":
        path = str(cls.exportBundledFor("upgrade_pkg_six", "six") or "").strip()
        if not path or not os.path.isdir(path):
            raise RuntimeError("内置六目升级包释放失败，请手动选择安装包")
        return _adopt_six_bundled(path)

    path = str(cls.exportBundledFor("yolo_pkg", "yolo") or "").strip()
    if not path or not os.path.isdir(path):
        raise RuntimeError("内置 YOLO 模型释放失败，请手动选择 .rknn 文件")
    return _adopt_yolo_bundled(path)


def _adopt_six_bundled(pkg_dir):
    tars = [os.path.join(pkg_dir, n) for n in sorted(os.listdir(pkg_dir)) if SIX_TAR_RE.match(n)]
    if not tars:
        raise RuntimeError("内置六目升级包不完整：缺少 cyber-cap-*-aarch64.tar.gz")
    pkg = _verify_six_tarball(tars[0])
    pkg["dir"] = pkg_dir
    pkg["source"] = "bundled"
    with LOCK:
        _set_pkg("six", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("内置六目升级包已就绪：版本 %s，%d 个文件，%.1f MB，校验通过"
         % (pkg["version"], pkg["files"], pkg["bytes"] / 1048576.0))
    return pkg


def _adopt_yolo_bundled(pkg_dir):
    rknns = [os.path.join(pkg_dir, n) for n in sorted(os.listdir(pkg_dir)) if n.lower().endswith(".rknn")]
    if not rknns:
        raise RuntimeError("内置 YOLO 包不完整：缺少 .rknn 模型文件")
    sha_file = os.path.join(pkg_dir, "hand-model.sha256")
    want_sha = ""
    if os.path.isfile(sha_file):
        with open(sha_file, "r", encoding="ascii", errors="replace") as fh:
            want_sha = fh.read().strip()
    pkg = _verify_yolo_model(rknns[0], expected_sha=want_sha)
    pkg["dir"] = pkg_dir
    pkg["source"] = "bundled"
    with LOCK:
        _set_pkg("yolo", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("内置 YOLO 模型已就绪：%s（%.1f MB，SHA-256 %s...）"
         % (pkg["filename"], pkg["bytes"] / 1048576.0, pkg["sha256"][:12]))
    return pkg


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

    digest = file_sha256(tarballs[0])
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
    pkg = {"path": pkg_dir, "target_kind": "bino", "version": version, "sha256": digest,
           "files": count, "bytes": total, "source": source}
    with LOCK:
        _set_pkg("bino", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("双目升级包已就绪：版本 %s，%d 个文件，%.1f MB，签名校验通过"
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


def precheck(host, password, port=22, expected_serial="", target_kind="bino"):
    """Read versions without updating the active deployment's status."""
    kind = _normalize_kind(target_kind)
    host = _host_ip(host)
    previous = ()
    with LOCK:
        if expected_serial and host == UP["host"] and expected_serial == UP["serial"]:
            previous = (UP["result"] or {}).get("devices", ())
    info = read_versions(host, password, port, previous, expected_serial, target_kind=kind)
    out = dict(info, readonly=True, target_kind=kind)
    if kind in ("six", "yolo") and info.get("family") == "orbbec":
        out["family_mismatch"] = "检测到目标设备为双目设备（OrbbecCap），请切回「双目设备」入口或核对 IP"
    elif kind == "bino" and info.get("family") == "cybercap2":
        out["family_mismatch"] = "检测到目标设备为六目设备（CyberCap2），请切换到「六目设备」入口"
    return out


def _device_key(row):
    return row["role"], row["serial"]


def _readback_once(host, password, before, target_kind="bino"):
    info = read_versions(
        host, password, previous=before, expected_serial=before[0]["serial"], target_kind=target_kind
    )
    if target_kind == "bino" and info["role"] != before[0]["role"]:
        raise RuntimeError("目标设备的角色已改变，请重新选择设备")
    return info["devices"], info.get("version_warning", "")


def _upgrade_result(check, devices, warning):
    """Classify each original device using its active version and install receipt."""
    kind = check.get("target_kind", "bino")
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
            if kind == "yolo":
                want_sha = (check.get("model_sha") or "").lower()
                got_sha = (row.get("model_sha") or "").lower()
                if row.get("status") == "unreachable":
                    status = "pending"
                elif want_sha and got_sha == want_sha:
                    status = "verified"
                elif not error and key in check["verified"]:
                    status = "verified"
                else:
                    status = "old_version" if got_sha else "pending"
            elif kind == "six":
                observed = row.get("version") or row.get("active_version")
                if row.get("status") == "unreachable":
                    status = "pending"
                elif key in check["verified"]:
                    status = "verified"
                elif observed == target:
                    status = "version_updated" if error else "verified"
                elif observed:
                    status = "old_version"
                else:
                    status = "pending"
            else:
                installed = key in check["verified"]
                settled = row.get("update_state") == "settled"
                observed = row.get("active_version")
                previous = prior.get("active_version") or prior.get("version")
                if row.get("update_state") == "pending":
                    status = "pending"
                elif settled and observed and observed != target:
                    status = "old_version"
                elif installed:
                    status = "verified"
                elif settled and observed == target and previous and previous != target:
                    status = "version_updated"
                elif settled and observed == target and not error:
                    status = "verified"
                else:
                    status = "pending"
            row["upgrade_status"] = status
            statuses[key] = status
        rows.append(row)

    # For six-eye and YOLO, primary verification is on the target headset itself (not linked wrists).
    if kind in ("six", "yolo"):
        head_keys = [k for k in before if k[0] in ("head", "unknown")] or list(before.keys())
        outcomes = [statuses.get(key, "pending") for key in head_keys]
    else:
        outcomes = [statuses.get(key, "pending") for key in before]

    confirmed = sum(item in ("verified", "version_updated") for item in outcomes)
    if outcomes and confirmed == len(outcomes):
        state = "done"
        outcome = "updated" if error or "version_updated" in outcomes else "complete"
    elif confirmed:
        state = outcome = "partial"
    elif "pending" in outcomes:
        state = outcome = "unconfirmed"
    else:
        state = outcome = "error" if outcomes else "unconfirmed"
    return state, {
        "ok": state == "done",
        "outcome": outcome,
        "target_kind": kind,
        "host": check["host"],
        "version": target,
        "devices": rows,
        "version_warning": warning,
        "engine_error": error,
        "reboot_required": check.get("reboot_required", ""),
        "readback": True,
    }


def _readback(password, check):
    kind = check.get("target_kind", "bino")
    before = check["before"]
    unreachable = [dict(row, version="", active_version="", update_state="", status="unreachable")
                   if row["serial"] else row for row in before]
    delays = (0, 3, 6) if kind in ("six", "yolo") else (0, 4, 8, 16)
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            devices, warning = _readback_once(check["host"], password, before, target_kind=kind)
        except Exception:
            devices = unreachable
            warning = "暂时无法重新连接原设备，请恢复网络后复核。"
        state, result = _upgrade_result(check, devices, warning)
        if state == "done":
            return state, result
    return _upgrade_result(check, devices, warning)


def _publish_result(state, result):
    phases = {"done": "完成", "partial": "部分设备已更新", "unconfirmed": "待复核", "error": "安装未完成"}
    UP.update({"state": state, "phase": phases[state], "error": result["engine_error"], "result": result})


def recheck(started, password):
    with LOCK:
        check = UP["verification"]
        if UP["state"] == "running" or not check or started != UP["started"] or not UP["result"]:
            raise RuntimeError("该次操作结果不可复核，请从当前设备重新读取版本")
        previous_result = UP["result"]
    kind = check.get("target_kind", "bino")
    try:
        devices, warning = _readback_once(check["host"], password, check["before"], target_kind=kind)
    except Exception as exc:
        raise RuntimeError("暂时无法连接原设备，请确认手机已重新连上设备网络后再试") from exc
    state, result = _upgrade_result(check, devices, warning)
    with LOCK:
        if check is not UP["verification"] or UP["state"] == "running" or not UP["result"]:
            raise RuntimeError("记录已变化，请查看最新结果")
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
        self.verified = set()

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
            if kind == "install_verified":
                self.verified.add(
                    (str(rec.get("role")), str(rec.get("serial")), str(rec.get("version"))))
            if kind in ("apply_started", "install_verified"):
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
def start(host, password, expected_serial="", expected_wrists=None, package_sha256=None, target_kind="bino"):
    kind = _normalize_kind(target_kind)
    host = _host_ip(host)
    if kind == "bino" and expected_wrists is not None and (
        not isinstance(expected_wrists, list)
        or len(expected_wrists) > 12
        or any(not isinstance(sn, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sn) for sn in expected_wrists)
    ):
        raise RuntimeError("腕部序列号列表无效，请重新读取设备版本")
    with LOCK:
        if UP["state"] == "running":
            raise RuntimeError("正在执行安装或升级，请稍等")
        pkg = UP["pkgs"].get(kind) or (UP["pkg"] if UP["target_kind"] == kind else None)
        if not pkg:
            raise RuntimeError("请先选择并加载对应安装包")
        if package_sha256 is not None and package_sha256 != pkg["sha256"]:
            raise RuntimeError("安装包已变化，请重新检查并确认")
        UP.update({
            "state": "running",
            "phase": "核验目标设备与当前状态",
            "log": [],
            "error": "",
            "result": None,
            "verification": None,
            "started": time.time(),
            "ended": 0.0,
            "target_kind": kind,
            "pkg": pkg,
            "host": host,
            "serial": "",
            "cur_version": "",
        })
    target_fn = _run if kind == "bino" else (_run_six if kind == "six" else _run_yolo)
    threading.Thread(
        target=target_fn,
        args=(host, password, dict(pkg), expected_serial, expected_wrists),
        daemon=True,
    ).start()
    return {"started": True, "host": host, "target_kind": kind}


def _set_phase(msg):
    with LOCK:
        UP["phase"] = msg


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
        info = read_versions(host, password, expected_serial=expected_serial, target_kind="bino")
        before = info["devices"]
        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info["version"]})
        _purge_vendor_modules()
        sys.path.insert(0, host_dir)
        os.environ["ORBBEC_PROGRESS_PROTOCOL"] = "1"
        os.environ["ORBBECCAP_DEVICE_PASSWORD"] = password
        os.chdir(pkg_dir)
        _log("开始升级双目设备 %s（编号 %s），包版本 %s"
             % (host, info.get("name") or "-", pkg.get("version")))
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
        verified = {(ROLES[role], sn) for role, sn, ver in pipe.verified if role in ROLES and ver == version}
        check = {"target_kind": "bino", "host": host, "version": version, "before": before,
                 "engine_error": error, "verified": verified}
        _set_phase("重新连接设备，复核安装结果")
        _log("正在重新连接头戴和腕部，复核安装结果")
        state, result = _readback(password, check)
        for row in result["devices"]:
            if row["serial"]:
                _log("%s %s：%s" % (row["role"], row["serial"], row["version"] or "未读到版本"))
    else:
        state = "error"
        result = {"ok": False, "outcome": "error", "target_kind": "bino", "host": host, "version": version,
                  "devices": before, "engine_error": error, "readback": False}
    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("安装结果：" + UP["phase"])


def _run_six(host, password, pkg, expected_serial, _expected_wrists):
    """Deploy a CyberCap2 six-eye firmware package over shared Paramiko SSH/SFTP."""
    before = []
    error = ""
    attempted = False
    verified = set()
    reboot_required = ""
    pkg_sha = pkg["sha256"]
    version = pkg["version"]
    tar_path = pkg["path"]
    need_mb = max(80, int(pkg.get("unpacked_bytes", 120 * 1048576) / 1048576) + 80)
    tmp_mb = max(48, int(pkg.get("bytes", 40 * 1048576) / 1048576) + 20)
    cache_tar = "%s/%s.tar.gz" % (REMOTE_PKG_CACHE_DIR, pkg_sha)
    remote_upload = "/tmp/cybercap-upload-%s.tar.gz" % pkg_sha[:12]

    try:
        if not os.path.isfile(tar_path):
            raise RuntimeError("六目安装包文件不存在，请重新加载")
        _set_phase("读取六目设备信息与版本")
        info = read_versions(host, password, expected_serial=expected_serial, target_kind="six")
        if info.get("family") == "orbbec":
            raise RuntimeError("目标设备为双目设备（OrbbecCap），拒绝刷入六目固件")
        before = info["devices"]
        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info["version"]})
        _log("开始升级六目设备 %s（编号 %s / SN %s），目标版本 %s"
             % (host, info.get("name") or "-", info["serial"], version))

        client, username, used_pw = open_ssh(
            host, password=password, users=("cat", "root"), allow_factory=True, timeout=10
        )
        try:
            _set_phase("检查设备录制状态、磁盘空间与缓存")
            preflight = f"""set -e
if [ -e /run/cyber-cap/recording.active ] || [ -L /run/cyber-cap/recording.active ]; then
    echo "ERR:设备正在录制中，请先停止录制再升级" >&2; exit 11
fi
if [ -f /run/cyber-cap/recording.state ] && grep -Eq '"active"[[:space:]]*:[[:space:]]*true' /run/cyber-cap/recording.state 2>/dev/null; then
    echo "ERR:设备录制状态未空闲，请先停录" >&2; exit 11
fi
rm -rf /tmp/cybercap-install.* /tmp/cybercap-upload-*.tar.gz 2>/dev/null || true
free_root=$(df -Pm / | awk 'NR==2{{print $4}}')
free_tmp=$(df -Pm /tmp | awk 'NR==2{{print $4}}')
echo "SPACE root=${{free_root}}MB tmp=${{free_tmp}}MB"
if [ "${{free_root:-0}}" -lt {need_mb} ]; then
    echo "ERR:根分区空间不足（剩余 ${{free_root}}MB，至少需 {need_mb}MB）" >&2; exit 12
fi
if [ "${{free_tmp:-0}}" -lt {tmp_mb} ]; then
    echo "ERR:/tmp 空间不足（剩余 ${{free_tmp}}MB，至少需 {tmp_mb}MB）" >&2; exit 12
fi
if [ -f {shlex.quote(cache_tar)} ] && [ "$(sha256sum {shlex.quote(cache_tar)} 2>/dev/null | cut -d' ' -f1)" = {shlex.quote(pkg_sha)} ]; then
    echo "CACHE_HIT=1"
else
    echo "CACHE_HIT=0"
fi
"""
            rc, out, err = exec_cmd(client, sudo_script_cmd(preflight, username, used_pw), timeout=25)
            for line in (out + "\n" + err).splitlines():
                if line.strip() and not line.startswith("CACHE_HIT="):
                    _log(line.strip())
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or ("预检失败（码 %s）" % rc))
            cache_hit = "CACHE_HIT=1" in out

            if cache_hit:
                _log("设备已缓存相同安装包（%s...），跳过上传" % pkg_sha[:12])
            else:
                _set_phase("上传六目固件包…")
                _log("正在上传 %s（%.1f MB）..." % (os.path.basename(tar_path), pkg["bytes"] / 1048576.0))

                def _on_prog(sent, tot, pct):
                    _set_phase("正在上传六目安装包：%.1f / %.1f MB（%d%%）"
                               % (sent / 1048576.0, tot / 1048576.0, pct))

                sftp_upload(client, tar_path, remote_upload, on_progress=_on_prog)
                _log("上传完成，正在校验远端 SHA-256 并写入缓存...")
                stage_cmd = f"""set -e
got=$(sha256sum {shlex.quote(remote_upload)} 2>/dev/null | cut -d' ' -f1)
if [ "$got" != {shlex.quote(pkg_sha)} ]; then
    rm -f {shlex.quote(remote_upload)}
    echo "ERR:上传文件校验失败（期望 {pkg_sha[:12]}，实得 $got）" >&2; exit 13
fi
mkdir -p {shlex.quote(REMOTE_PKG_CACHE_DIR)}
chmod 0755 {shlex.quote(REMOTE_PKG_CACHE_DIR)}
install -m 0644 {shlex.quote(remote_upload)} {shlex.quote(cache_tar)}.tmp
mv -f {shlex.quote(cache_tar)}.tmp {shlex.quote(cache_tar)}
rm -f {shlex.quote(remote_upload)}
find {shlex.quote(REMOTE_PKG_CACHE_DIR)} -maxdepth 1 -name '*.tar.gz' ! -name {shlex.quote(pkg_sha + '.tar.gz')} -delete || true
echo "CACHE_READY=1"
"""
                rc2, out2, err2 = exec_cmd(client, sudo_script_cmd(stage_cmd, username, used_pw), timeout=40)
                if rc2 != 0:
                    raise RuntimeError(err2.strip() or out2.strip() or "远端包校验或缓存写入失败")
                _log("安装包远端 SHA-256 校验通过")

            attempted = True
            _set_phase("正在解压并执行设备端 converge.sh 收敛升级…")
            _log("开始在设备端解压并执行 payload/converge.sh ...")
            apply_script = f"""set -e
umask 022
exec 9>/tmp/cybercap-deploy.lock
flock -n 9 || {{ echo "ERR:设备上已有另一升级进程运行中" >&2; exit 73; }}
stage=$(mktemp -d /tmp/cybercap-install.XXXXXXXXXX)
cleanup() {{
    rc=$?
    trap - EXIT
    rm -rf -- "$stage" 2>/dev/null || true
    exit "$rc"
}}
trap cleanup EXIT
echo "{pkg_sha}  {cache_tar}" | sha256sum -c --quiet
tar -xzf {shlex.quote(cache_tar)} -C "$stage"
bash "$stage/payload/converge.sh"
echo "__SIX_VER__=$(cat /var/lib/cyber-cap/ota/installed_version 2>/dev/null || true)"
echo "__SIX_REBOOT__=$(tr '\\n' ',' < /run/cyber-cap/reboot-required 2>/dev/null | sed 's/,$//' || true)"
"""

            def _on_line(line):
                clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
                if not clean:
                    return
                if clean.startswith("__SIX_VER__="):
                    val = clean.split("=", 1)[1].strip()
                    if val == version:
                        verified.add((info["role"], info["serial"]))
                    return
                if clean.startswith("__SIX_REBOOT__="):
                    nonlocal reboot_required
                    reboot_required = clean.split("=", 1)[1].strip()
                    return
                if "[converge]" in clean:
                    _set_phase(clean.replace("[converge]", "").strip()[:80])
                _log(clean)

            rc3, _lines = exec_stream(
                client, sudo_script_cmd(apply_script, username, used_pw), on_line=_on_line, timeout=600
            )
            if rc3 != 0:
                error = "六目设备收敛脚本返回错误码 %s" % rc3
            if reboot_required:
                _log("设备提示需要重启生效：" + reboot_required)
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)

    if error:
        _log("部署结果异常：" + error)

    check = None
    if attempted:
        check = {
            "target_kind": "six",
            "host": host,
            "version": version,
            "before": before,
            "engine_error": error,
            "verified": verified,
            "reboot_required": reboot_required,
        }
        _set_phase("重新读取六目设备版本以核验结果")
        _log("正在回读六目设备版本...")
        state, result = _readback(password, check)
        for row in result["devices"]:
            if row["serial"] and row["role"] == "head":
                _log("六目设备 %s（%s）：当前版本 %s"
                     % (row.get("name") or "-", row["serial"], row["version"] or "未读到"))
    else:
        state = "error"
        result = {
            "ok": False,
            "outcome": "error",
            "target_kind": "six",
            "host": host,
            "version": version,
            "devices": before,
            "engine_error": error,
            "reboot_required": reboot_required,
            "readback": False,
        }

    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("六目升级结果：" + UP["phase"])


def _run_yolo(host, password, pkg, expected_serial, _expected_wrists):
    """Upload and atomically install hand_yolo*.rknn on a CyberCap2 six-eye device."""
    before = []
    error = ""
    attempted = False
    verified = set()
    want_sha = pkg["sha256"].lower()
    model_path = pkg["path"]
    version = pkg["version"]
    remote_tmp = "/tmp/hand_yolo.rknn.upload"

    try:
        if not os.path.isfile(model_path):
            raise RuntimeError("YOLO 模型文件不存在，请重新加载")
        _set_phase("读取六目设备状态与当前模型")
        info = read_versions(host, password, expected_serial=expected_serial, target_kind="yolo")
        if info.get("family") == "orbbec":
            raise RuntimeError("目标设备为双目设备（OrbbecCap），YOLO .rknn 模型仅适用于六目设备（CyberCap2）")
        before = info["devices"]
        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info.get("model_sha", "")[:12] or "无"})
        _log("开始部署 YOLO 模型至 %s（编号 %s / SN %s）：%s"
             % (host, info.get("name") or "-", info["serial"], pkg.get("filename")))

        client, username, used_pw = open_ssh(
            host, password=password, users=("cat", "root"), allow_factory=True, timeout=10
        )
        try:
            _set_phase("检查设备录制状态与已安装模型摘要")
            check_script = f"""set -e
if [ -e /run/cyber-cap/recording.active ] || [ -L /run/cyber-cap/recording.active ]; then
    echo "ERR:设备正在录制中，请先停止录制再更新模型" >&2; exit 11
fi
cur=$(sha256sum {shlex.quote(REMOTE_MODEL_DST)} 2>/dev/null | cut -d' ' -f1 || true)
echo "CUR_SHA=$cur"
"""
            rc, out, err = exec_cmd(client, sudo_script_cmd(check_script, username, used_pw), timeout=20)
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or "模型安装前预检失败")

            cur_sha = ""
            for line in out.splitlines():
                if line.startswith("CUR_SHA="):
                    cur_sha = line.split("=", 1)[1].strip().lower()

            attempted = True
            if cur_sha == want_sha:
                _log("设备当前模型 SHA-256 已与目标一致（%s...），无需重复上传" % want_sha[:12])
                verified.add((info["role"], info["serial"]))
            else:
                _set_phase("正在上传 YOLO RKNN 模型…")
                _log("正在上传 %s（%.1f MB）..." % (pkg.get("filename"), pkg["bytes"] / 1048576.0))

                def _on_prog(sent, tot, pct):
                    _set_phase("正在上传 YOLO 模型：%.1f / %.1f MB（%d%%）"
                               % (sent / 1048576.0, tot / 1048576.0, pct))

                sftp_upload(client, model_path, remote_tmp, on_progress=_on_prog)

                _set_phase("校验并安装模型到 %s" % REMOTE_MODEL_DST)
                install_script = f"""set -e
got=$(sha256sum {shlex.quote(remote_tmp)} 2>/dev/null | cut -d' ' -f1)
if [ "$got" != {shlex.quote(want_sha)} ]; then
    rm -f {shlex.quote(remote_tmp)}
    echo "ERR:上传模型 SHA-256 校验失败（期望 {want_sha[:12]}，实得 $got）" >&2; exit 13
fi
mkdir -p $(dirname {shlex.quote(REMOTE_MODEL_DST)}) $(dirname {shlex.quote(REMOTE_MODEL_SHA_DST)})
tmp_dst=$(mktemp {shlex.quote(REMOTE_MODEL_DST)}.install.XXXXXX)
trap 'rm -f "$tmp_dst" {shlex.quote(remote_tmp)}' EXIT HUP INT TERM
install -m 0644 {shlex.quote(remote_tmp)} "$tmp_dst"
[ "$(sha256sum "$tmp_dst" | cut -d' ' -f1)" = {shlex.quote(want_sha)} ]
mv -f "$tmp_dst" {shlex.quote(REMOTE_MODEL_DST)}
printf '%s\\n' {shlex.quote(want_sha)} > {shlex.quote(REMOTE_MODEL_SHA_DST)}
chmod 0644 {shlex.quote(REMOTE_MODEL_SHA_DST)}
sync
[ "$(sha256sum {shlex.quote(REMOTE_MODEL_DST)} | cut -d' ' -f1)" = {shlex.quote(want_sha)} ]
echo "MODEL_INSTALLED=1"
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet cybercap-video-recording.service; then
    if [ ! -e /run/cyber-cap/recording.active ]; then
        systemctl restart cybercap-video-recording.service >/dev/null 2>&1 && echo "SERVICE_RESTARTED=1" || echo "SERVICE_RESTARTED=0"
    fi
fi
"""
                rc2, out2, err2 = exec_cmd(client, sudo_script_cmd(install_script, username, used_pw), timeout=45)
                for line in (out2 + "\n" + err2).splitlines():
                    s = line.strip()
                    if s == "MODEL_INSTALLED=1":
                        _log("模型已安装并回读 SHA-256 验证通过：" + REMOTE_MODEL_DST)
                        verified.add((info["role"], info["serial"]))
                    elif s == "SERVICE_RESTARTED=1":
                        _log("已热重启 cybercap-video-recording.service，新 YOLO 模型立即生效")
                    elif s == "SERVICE_RESTARTED=0":
                        _log("提示：未能热重启录制服务，重启设备后新模型将自动生效")
                    elif s:
                        _log(s)
                if rc2 != 0:
                    raise RuntimeError(err2.strip() or out2.strip() or ("模型安装失败（码 %s）" % rc2))
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)

    if error:
        _log("YOLO 部署异常：" + error)

    check = None
    if attempted:
        check = {
            "target_kind": "yolo",
            "host": host,
            "version": version,
            "model_sha": want_sha,
            "before": before,
            "engine_error": error,
            "verified": verified,
        }
        _set_phase("正在回读设备端模型摘要以核验结果")
        state, result = _readback(password, check)
    else:
        state = "error"
        result = {
            "ok": False,
            "outcome": "error",
            "target_kind": "yolo",
            "host": host,
            "version": version,
            "devices": before,
            "engine_error": error,
            "readback": False,
        }

    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("YOLO 安装结果：" + UP["phase"])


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
