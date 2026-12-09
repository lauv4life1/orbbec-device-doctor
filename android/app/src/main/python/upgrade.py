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
UPGRADE_MODES = ("head_wrists", "head_only")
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
    "upgrade_mode": "head_wrists",
    "pkg": None,              # Active package summary
    "pkgs": {"bino": None, "six": None, "yolo": None},
    "host": "",
    "serial": "",
    "cur_version": "",
    "progress": None,
}

BASE_DIR = ""
KEEP_PREFIXES = ("scripts/host/", "scripts/config/", "scripts/device/")
KEEP_RELEASES = re.compile(
    r"^Releases/(?:orbbeccap-[^/]+-armhf\.tar\.gz|hand_bigin2\.img|RELEASE_NOTES_[^/]*\.md)$")
PACKAGE_RE = re.compile(r"^Releases/(orbbeccap-(.+)-armhf\.tar\.gz)$")
SIX_TAR_RE = re.compile(r"^cyber-cap-(\d+\.\d+\.\d+)-aarch64\.tar\.gz$")
CYBERWRIST_TAR_RE = re.compile(r"^cyber-wrist-(\d+\.\d+\.\d+)-armhf\.tar\.gz$")
SIX_REQUIRED_BINS = (
    "video_recording",
    "hardware_interface",
    "health_monitor",
    "update_manager",
    "hand_inference",
    "clock_sync",
)
CYBERWRIST_REQUIRED_BINS = (
    "cyberwrist_pipeline",
    "cyberwrist_hwctl",
    "cyberwrist_health",
    "ota_agent",
    "cyberwrist_usb_eject",
)
MAX_ZIP = 512 * 1024 * 1024
MAX_RKNN = 64 * 1024 * 1024
NESTED = [
    "deploy_launcher", "deploy_native", "deploy_storage", "deploy_upload",
    "seal_upload_secret", "binary_deploy", "linked_wrists",
    "orbbec_engineering_package", "orbbec_engineering_ssh", "password_ssh",
    "deploy_progress", "deploy_lease", "deployment_identity",
    "deployment_model", "deployment_network", "deployment_paths",
    "deployment_services", "factory_identity", "numeric_release_proof",
    "ssh_bootstrap_handoff", "ssh_factory_install", "ssh_install_space",
    "ssh_legacy_upgrade", "ssh_package_upload", "source_deploy",
    "backup_device_file",
]
REMOTE_MODEL_DST = "/var/lib/cyber-cap/ml_models/hand_yolo.rknn"
REMOTE_MODEL_SHA_DST = "/etc/cyber-cap/hand-model.sha256"
REMOTE_PKG_CACHE_DIR = "/var/lib/cyber-cap/deploy-cache"
CYBERWRIST_REMOTE_CACHE_DIR = "/userdata/cyber-wrist/pkgcache"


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


def _normalize_mode(upgrade_mode, target_kind="bino"):
    if target_kind == "yolo":
        return "head_only"
    if target_kind == "bino":
        return "head_wrists"
    mode = (upgrade_mode or "head_wrists").strip().lower()
    if mode not in UPGRADE_MODES:
        raise RuntimeError("未知升级模式：%s" % upgrade_mode)
    return mode


def _set_pkg(kind, pkg):
    UP["pkgs"][kind] = pkg
    UP["target_kind"] = kind
    UP["pkg"] = pkg


def state_snapshot():
    with LOCK:
        data = {k: UP[k] for k in ("state", "phase", "log", "error", "result",
                                   "started", "ended", "target_kind", "upgrade_mode",
                                   "pkg", "host", "serial", "cur_version")}
        data["pkgs"] = dict(UP["pkgs"])
        prog = UP.get("progress")
        if isinstance(prog, dict):
            data["progress"] = {
                "percent": prog.get("percent", 0),
                "headline": prog.get("headline", ""),
                "detail": prog.get("detail", ""),
                "devices": [dict(d) for d in (prog.get("devices") or ())],
            }
        else:
            data["progress"] = None
    data["elapsed"] = int((data["ended"] or time.time()) - data["started"]) if data["started"] else 0
    if data["progress"] is not None:
        data["progress"]["elapsed"] = data["elapsed"]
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
                   "error": "", "result": None, "verification": None, "started": 0.0, "progress": None})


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


def _zip_native_root(zf):
    for name in zf.namelist():
        norm = name.replace("\\", "/")
        if norm.endswith("scripts/host/deploy_native.py"):
            return norm[:-len("scripts/host/deploy_native.py")]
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


def _verify_cyberwrist_tarball(tar_path):
    """Verify CyberWrist release tarball structure, PACKAGE_META, yolov8n.rknn, and manifest.sha256."""
    if not os.path.isfile(tar_path):
        raise RuntimeError("找不到六目腕部安装包：%s" % tar_path)
    fname = os.path.basename(tar_path)
    m = CYBERWRIST_TAR_RE.match(fname)
    if not m:
        raise RuntimeError("腕部包文件名需符合 cyber-wrist-X.Y.Z-armhf.tar.gz（当前：%s）" % fname)
    expected_ver = m.group(1)
    pkg_sha = file_sha256(tar_path)
    members = {}
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            rel = member.name.lstrip("./")
            if not rel or rel == ".":
                continue
            if member.issym() or member.islnk():
                raise RuntimeError("腕部安装包包含不安全符号链接：%s" % rel)
            safe = _safe_rel(rel)
            if not safe or safe != rel.rstrip("/"):
                raise RuntimeError("腕部安装包包含非法路径：%s" % rel)
            if member.isfile():
                members[safe] = member

        for b in CYBERWRIST_REQUIRED_BINS:
            if "bin/" + b not in members:
                raise RuntimeError("腕部安装包缺少核心二进制：bin/%s" % b)
        for req in ("scripts/converge.sh", "VERSION", "manifest.sha256", "models/yolov8n.rknn", "scripts/hand-model.sha256"):
            if req not in members:
                raise RuntimeError("腕部安装包缺少必要文件：%s" % req)

        pkg_ver = tf.extractfile(members["VERSION"]).read().decode("utf-8", "replace").strip()
        if pkg_ver != expected_ver:
            raise RuntimeError("腕部包 VERSION(%s) 与文件名版本(%s)不一致" % (pkg_ver, expected_ver))

        if "PACKAGE_META" in members:
            meta_raw = tf.extractfile(members["PACKAGE_META"]).read().decode("utf-8", "replace")
            meta = {}
            for line in meta_raw.splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    meta[k.strip()] = v.strip()
            if meta.get("device_model") != "cyber-wrist" or meta.get("arch") != "armhf":
                raise RuntimeError("腕部安装包 PACKAGE_META 不匹配：%s" % meta_raw[:120])

        model_want = tf.extractfile(members["scripts/hand-model.sha256"]).read().decode("ascii", "replace").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", model_want):
            raise RuntimeError("腕部安装包 hand-model.sha256 格式无效")

        manifest_lines = tf.extractfile(members["manifest.sha256"]).read().decode("utf-8", "replace").splitlines()
        checks = {}
        for line in manifest_lines:
            if not line.strip():
                continue
            parts = line.split("  ", 1)
            if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0].strip().lower()):
                raise RuntimeError("腕部安装包 manifest.sha256 格式无效")
            rel = parts[1].strip().lstrip("./")
            checks[rel] = parts[0].strip().lower()

        if set(checks) != (set(members) - {"manifest.sha256"}):
            raise RuntimeError("腕部安装包文件清单与 manifest.sha256 不一致")

        for rel, want in checks.items():
            h = hashlib.sha256()
            fh = tf.extractfile(members[rel])
            for chunk in iter(lambda: fh.read(262144), b""):
                h.update(chunk)
            if h.hexdigest().lower() != want:
                raise RuntimeError("腕部安装包校验失败：%s SHA-256 不匹配" % rel)
        if checks.get("models/yolov8n.rknn") != model_want:
            raise RuntimeError("腕部安装包 yolov8n.rknn 与 hand-model.sha256 不匹配")

    return {
        "path": tar_path,
        "version": expected_ver,
        "sha256": pkg_sha,
        "model_sha": model_want,
        "bytes": os.path.getsize(tar_path),
        "filename": fname,
        "files": len(members),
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
            native_root = None if root is not None else _zip_native_root(zf)
            if root is not None:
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
                engine_mode = "binary"
            elif native_root is not None:
                native_host = {
                    "scripts/host/deploy_native.py",
                    "scripts/host/deploy_storage.py",
                    "scripts/host/deploy_typed_wifi_guard.py",
                    "scripts/host/deploy_upload.py",
                    "scripts/host/seal_upload_secret.py",
                    "scripts/host/upload.json",
                }
                present = set()
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    norm = info.filename.replace("\\", "/")
                    if not norm.startswith(native_root):
                        continue
                    rel = _safe_rel(norm[len(native_root):])
                    if not rel:
                        continue
                    keep = (rel in native_host) or rel.startswith("scripts/device/") or KEEP_RELEASES.match(rel)
                    if not keep:
                        continue
                    if rel in native_host:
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
                for req in ("scripts/host/deploy_native.py", "scripts/host/upload.json"):
                    if req not in present:
                        raise RuntimeError("经典双目升级包缺少文件：%s" % req)
                if not versions:
                    raise RuntimeError("升级包里没有 Releases/orbbeccap-*-armhf.tar.gz")
                engine_mode = "native"
            else:
                raise RuntimeError("不是完整的双目升级包：缺少 scripts/host/deploy_launcher.py 或 deploy_native.py")
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    shutil.rmtree(target, ignore_errors=True)
    os.replace(staging, target)
    for name in os.listdir(BASE_DIR):
        if name.startswith("pkg-") and os.path.join(BASE_DIR, name) != target:
            shutil.rmtree(os.path.join(BASE_DIR, name), ignore_errors=True)

    if engine_mode == "native":
        return _adopt_bino_native(target, "zip", bundle_id="custom")

    report = _engine_dry_run(target)
    version = report.get("version") or sorted(versions, key=_version_key)[-1]
    pkg = {"path": target, "target_kind": "bino", "version": version, "sha256": digest,
           "files": count, "bytes": total, "source": "zip",
           "engine": "binary", "supports_wrists": True, "bundle_id": "custom"}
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
        wrist_tar = ""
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
                    if SIX_TAR_RE.match(base) and not tar_path:
                        dest = os.path.join(staging, base)
                        with zf.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, 1024 * 1024)
                        tar_path = dest
                    elif CYBERWRIST_TAR_RE.match(base) and not wrist_tar:
                        dest = os.path.join(staging, base)
                        with zf.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, 1024 * 1024)
                        wrist_tar = dest
            if not tar_path:
                raise RuntimeError("ZIP 中未找到 cyber-cap-X.Y.Z-aarch64.tar.gz")
        else:
            raise RuntimeError("请选择六目安装包（cyber-cap-X.Y.Z-aarch64.tar.gz 或包含该包的 ZIP）")

        pkg = _verify_six_tarball(tar_path)
        wrist_pkg = _verify_cyberwrist_tarball(wrist_tar) if wrist_tar else None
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
    if wrist_pkg is not None:
        wrist_pkg["path"] = os.path.join(target, wrist_pkg["filename"])
        pkg["wrist_pkg"] = wrist_pkg
        pkg["wrist_version"] = wrist_pkg["version"]
    else:
        # Preserve bundled CyberWrist package if already extracted on disk so head+wrists still works
        existing_six = UP["pkgs"].get("six")
        if existing_six and existing_six.get("wrist_pkg") and os.path.isfile(existing_six["wrist_pkg"].get("path", "")):
            pkg["wrist_pkg"] = dict(existing_six["wrist_pkg"])
            pkg["wrist_version"] = existing_six["wrist_pkg"]["version"]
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
    """返回双目（多版本）、六目（含配套腕部）与 YOLO 内置包可用性及版本摘要。"""
    cls = _asset_bridge()
    if cls is None:
        empty = {"available": False, "version": ""}
        return {"available": False, "version": "", "bino": dict(empty, options=[]),
                "six": dict(empty, wrist_version=""), "yolo": dict(empty)}

    def _ver(asset_name, fname="VERSION"):
        try:
            if asset_name == "upgrade_pkg" and fname == "VERSION":
                return str(cls.bundledVersion() or "").strip()
            if fname == "VERSION":
                return str(cls.bundledVersionFor(asset_name) or "").strip()
            return str(cls.bundledFileFor(asset_name, fname) or "").strip()
        except Exception:
            return ""

    bino_ver = _ver("upgrade_pkg")
    six_ver = _ver("upgrade_pkg_six")
    six_wrist_ver = _ver("upgrade_pkg_six", "WRIST_VERSION")
    yolo_ver = _ver("yolo_pkg")

    bino_options = []
    if bino_ver:
        bino_options.append({
            "id": "upgrade_pkg",
            "version": bino_ver,
            "label": "v%s（统一兼容版 · 自动适配头戴及在线腕部）" % bino_ver,
            "short_label": "v%s（统一兼容版）" % bino_ver,
            "supports_wrists": True,
            "engine": "binary",
        })

    return {
        "available": bool(bino_options),
        "version": bino_ver,
        "bino": {
            "available": bool(bino_options),
            "version": bino_ver,
            "options": bino_options,
        },
        "six": {
            "available": bool(six_ver),
            "version": six_ver,
            "wrist_version": six_wrist_ver,
        },
        "yolo": {"available": bool(yolo_ver), "version": yolo_ver},
    }


@_serialized_package_change
def prepare_bundled(target_kind="bino", bundle_id=None, upgrade_mode=None):
    """释放并校验 APK 内置包（支持双目多版本 / 六目 / YOLO）。"""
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
        return _adopt(path, "bundled", bundle_id="upgrade_pkg")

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
    wrist_tars = [os.path.join(pkg_dir, n) for n in sorted(os.listdir(pkg_dir)) if CYBERWRIST_TAR_RE.match(n)]
    if wrist_tars:
        wrist_pkg = _verify_cyberwrist_tarball(wrist_tars[0])
        pkg["wrist_pkg"] = wrist_pkg
        pkg["wrist_version"] = wrist_pkg["version"]
    pkg["dir"] = pkg_dir
    pkg["source"] = "bundled"
    with LOCK:
        _set_pkg("six", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    wrist_note = (" + 腕部 v%s" % pkg["wrist_version"]) if pkg.get("wrist_version") else ""
    _log("内置六目升级包已就绪：头戴 v%s%s，校验通过" % (pkg["version"], wrist_note))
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


def _adopt(pkg_dir, source, bundle_id="upgrade_pkg"):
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
           "files": count, "bytes": total, "source": source,
           "engine": "binary", "supports_wrists": True, "bundle_id": bundle_id}
    with LOCK:
        _set_pkg("bino", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("双目升级包已就绪：版本 %s，%d 个文件，%.1f MB，签名校验通过"
         % (version, count, total / 1048576.0))
    return pkg


def _adopt_bino_native(pkg_dir, source, bundle_id="custom"):
    """Validate and adopt a 0.3.x OrbbecCap release directory powered by deploy_native.py."""
    from pathlib import Path
    required = ("scripts/host/deploy_native.py", "scripts/host/upload.json", "Releases/hand_bigin2.img")
    for rel in required:
        if not os.path.isfile(os.path.join(pkg_dir, *rel.split("/"))):
            raise RuntimeError("经典双目升级包不完整：缺少 %s" % rel)
    releases_dir = os.path.join(pkg_dir, "Releases")
    tarballs = [os.path.join(releases_dir, n) for n in sorted(os.listdir(releases_dir))
                if PACKAGE_RE.match("Releases/" + n)]
    if not tarballs:
        raise RuntimeError("经典双目升级包里没有 Releases/orbbeccap-*-armhf.tar.gz")

    tar_path = tarballs[0]
    model_path = os.path.join(releases_dir, "hand_bigin2.img")
    host_dir = os.path.join(pkg_dir, "scripts", "host")
    _purge_vendor_modules()
    sys.path.insert(0, host_dir)
    old_cwd = os.getcwd()
    try:
        os.chdir(pkg_dir)
        import deploy_native
        info = deploy_native.package_info(Path(tar_path), Path(model_path))
        file_hashes = info.get("file_hashes") or {}
        if file_hashes:
            with tarfile.open(tar_path, "r:gz") as tf:
                by_name = {m.name.lstrip("./"): m for m in tf.getmembers() if m.isfile()}
                for rel, want_sha in file_hashes.items():
                    if rel not in by_name:
                        raise RuntimeError("经典双目包缺失文件：%s" % rel)
                    h = hashlib.sha256()
                    fh = tf.extractfile(by_name[rel])
                    for chunk in iter(lambda: fh.read(262144), b""):
                        h.update(chunk)
                    if h.hexdigest().lower() != want_sha.lower():
                        raise RuntimeError("经典双目包校验失败：%s SHA-256 不匹配" % rel)
        version = info.get("version") or ""
        digest = info.get("sha") or file_sha256(tar_path)
    finally:
        os.chdir(old_cwd)

    if not version:
        m = PACKAGE_RE.match("Releases/" + os.path.basename(tar_path))
        version = m.group(2) if m else "0.3.42"
    count = total = 0
    for root, _, files in os.walk(pkg_dir):
        for name in files:
            count += 1
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    pkg = {
        "path": pkg_dir,
        "target_kind": "bino",
        "version": version,
        "sha256": digest,
        "files": count,
        "bytes": total,
        "source": source,
        "engine": "native",
        "supports_wrists": False,
        "bundle_id": bundle_id,
    }
    with LOCK:
        _set_pkg("bino", pkg)
        UP.update({"state": "idle", "phase": "", "log": [],
                   "error": "", "result": None, "verification": None, "started": 0.0})
    _log("经典双目升级包已就绪：版本 %s，%d 个文件，%.1f MB，逐文件 SHA-256 校验通过（仅单头戴模式）"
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
    upgrade_mode = check.get("upgrade_mode", "head_wrists")
    before = {_device_key(row): row for row in check["before"] if row["serial"]}
    target = check["version"]
    wrist_target = check.get("wrist_version") or target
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
                want_ver = wrist_target if row.get("role") in ("left", "right") else target
                if row.get("status") == "unreachable":
                    status = "pending"
                elif key in check["verified"]:
                    status = "verified"
                elif observed == want_ver:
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

    # For YOLO, or six-eye headset-only mode, verify only the target headset itself.
    if kind == "yolo" or (kind == "six" and upgrade_mode == "head_only"):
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
        "upgrade_mode": upgrade_mode,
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


_ENGINE_ROLE_MAP = {
    "main_rig": "head",
    "wrist_cam_left": "left",
    "wrist_cam_right": "right",
    "0": "head",
    "1": "left",
    "2": "right",
}


def _zh_engine_stage(msg):
    text = str(msg or "").strip()
    if not text:
        return ""
    low = text.lower()
    if "uploading package:" in low or "uploading package (" in low:
        m = re.search(r"(\d+)%", text)
        return ("正在上传固件 %s%%" % m.group(1)) if m else "正在上传固件"
    if "uploading and installing" in low:
        return "正在传输并写入固件"
    if "verifying package" in low:
        return "本地校验安装包完整性"
    if "connecting and reading manufacturer identity" in low:
        return "连接设备并读取编号与身份"
    if "installing headset first" in low:
        return "先升级头戴，随后并行升级腕部"
    if "waiting for headset ap" in low or "waiting for wrists to reconnect" in low:
        return "等待头戴热点恢复与腕部重新上线"
    if "linked wrist(s) are online" in low:
        return "腕部已重新上线，准备并行升级"
    if "in parallel after headset" in low:
        return "正在并行升级左右腕部"
    if "retrying" in low:
        return "检测到短时波动，正在自动重试"
    if "checking" in low and "client(s) of headset ap" in low:
        return "正在探测头戴热点下联腕部"
    if "checking wrist ap subnet" in low:
        return "检查腕部热点子网与兼容性"
    if "wrist ap subnet compatibility verified" in low:
        return "腕部网络兼容性已通过"
    if "checking current installation state" in low:
        return "检查设备当前固件状态"
    if "preparing installer" in low:
        return "准备设备端安装器"
    if "clock service lifecycle verified" in low:
        return "时钟同步服务检查通过"
    if "rebooting headset" in low:
        return "头戴正在重启激活新驱动并核验"
    if "required ap+sta verified" in low:
        return "热点与无线状态核验通过"
    if "linked wrist deployed and verified" in low:
        return "腕部升级并核验完成"
    if "all " in low and "linked wrist(s) deployed and verified" in low:
        return "全部腕部升级并核验完成"
    if "waiting before installation" in low:
        return "等待设备录制或占锁任务结束"
    if "installation verified" in low:
        return "安装已写入并核验"
    if "failed" in low:
        return "操作异常：" + text[:90]
    return text[:90]


def _init_progress(devices, headline="准备开始…"):
    rows = []
    for dev in devices:
        rows.append({
            "key": dev["key"],
            "label": dev["label"],
            "name": dev.get("name") or "",
            "host": dev.get("host") or "",
            "serial": dev.get("serial") or "",
            "status": dev.get("status") or "pending",
            "status_zh": dev.get("status_zh") or "等待中",
            "detail": dev.get("detail") or "等待开始",
            "pct": int(dev.get("pct") or 0),
        })
    with LOCK:
        UP["progress"] = {
            "percent": 2,
            "headline": headline,
            "detail": "",
            "devices": rows,
        }


def _recalc_overall_locked(prog):
    devs = prog.get("devices") or []
    if not devs:
        return
    avg = sum(max(0, min(100, int(d.get("pct") or 0))) for d in devs) / float(len(devs))
    # Cap at 96% while overall job is still running until readback publishes final 100%.
    if all(d.get("status") == "done" for d in devs):
        prog["percent"] = max(prog.get("percent", 0), 96)
    else:
        prog["percent"] = max(prog.get("percent", 0), min(95, int(avg)))


def _update_progress(key=None, *, status=None, status_zh=None, detail=None, pct=None,
                     headline=None, summary_detail=None, overall_pct=None):
    with LOCK:
        prog = UP.get("progress")
        if not isinstance(prog, dict):
            return
        if headline is not None:
            prog["headline"] = headline
        if summary_detail is not None:
            prog["detail"] = summary_detail
        if key is not None:
            for d in prog.get("devices") or []:
                if d.get("key") == key:
                    if status is not None:
                        d["status"] = status
                    if status_zh is not None:
                        d["status_zh"] = status_zh
                    if detail is not None:
                        d["detail"] = detail
                    if pct is not None:
                        d["pct"] = max(int(d.get("pct") or 0), max(0, min(100, int(pct))))
                    break
        if overall_pct is not None:
            prog["percent"] = max(0, min(100, int(overall_pct)))
        else:
            _recalc_overall_locked(prog)


def _finalize_progress_from_result(state, result):
    devices = (result or {}).get("devices") or []
    kind = (result or {}).get("target_kind") or "bino"
    by_role = {d.get("role"): d for d in devices if d.get("role")}
    status_map = {
        "verified": ("done", "已完成 ✓", 100),
        "version_updated": ("done", "已更新 ✓", 100),
        "old_version": ("error", "仍为旧版本", 100),
        "pending": ("waiting", "待复核", 90),
    }
    with LOCK:
        prog = UP.get("progress")
        if not isinstance(prog, dict):
            return
        for row in prog.get("devices") or []:
            key = row.get("key")
            dev = by_role.get("head" if key in ("six", "yolo") else key)
            if dev:
                st, zh, pct = status_map.get(dev.get("upgrade_status"), (None, None, None))
                if st:
                    row["status"] = st
                    row["status_zh"] = zh
                    row["pct"] = pct
                ver = dev.get("version")
                if kind == "yolo":
                    row["detail"] = "模型 SHA 已核验" if row["status"] == "done" else (row.get("detail") or "待复核")
                elif ver:
                    row["detail"] = "当前版本 v" + ver
        if state == "done":
            prog["percent"] = 100
            prog["headline"] = "全部设备安装并核验完成"
            prog["detail"] = ""
        elif state == "partial":
            prog["percent"] = 100
            prog["headline"] = "部分设备已完成，请检查未完成设备"
        elif state == "unconfirmed":
            prog["percent"] = 95
            prog["headline"] = "安装已下发，等待设备上线复核"
        else:
            prog["headline"] = "安装未完成，请查看详情"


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

    def _apply_device_stage(self, role_key, stage, message, pct=None):
        zh = _zh_engine_stage(message)
        low = (message or "").lower()
        if stage == "upload":
            p = int(pct or 0)
            _update_progress(
                role_key,
                status="uploading",
                status_zh="上传固件 %d%%" % p,
                detail=zh or ("上传固件 %d%%" % p),
                pct=20 + int(p * 0.45),
            )
            return
        if stage == "apply_started":
            _update_progress(role_key, status="installing", status_zh="写入安装中", detail="正在设备端写入并替换系统", pct=72)
            return
        if stage == "install_verified":
            _update_progress(role_key, status="verifying", status_zh="服务核验中", detail="校验启动状态与服务健康", pct=90)
            return
        if stage == "verified":
            _update_progress(role_key, status="done", status_zh="已完成 ✓", detail="设备升级与网络核验通过", pct=100)
            return
        if stage == "checking":
            _update_progress(role_key, status="checking", status_zh="连接核验中", detail=zh or "已核对设备身份", pct=15)
            return
        if "reboot" in low:
            _update_progress(role_key, status="rebooting", status_zh="重启恢复中", detail=zh, pct=82)
        elif "waiting" in low or "retrying" in low:
            _update_progress(role_key, status="waiting", status_zh="等待就绪", detail=zh, pct=12)
        elif "required ap+sta verified" in low or "clock service" in low:
            _update_progress(role_key, status="verifying", status_zh="核验中", detail=zh, pct=95)
        elif "uploading" in low:
            _update_progress(role_key, status="uploading", status_zh="上传中", detail=zh, pct=25)
        elif "preparing" in low or "checking" in low:
            _update_progress(role_key, status="checking", status_zh="预检准备中", detail=zh, pct=18)
        else:
            _update_progress(role_key, detail=zh)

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
                role_s = str(rec.get("role"))
                self.verified.add((role_s, str(rec.get("serial")), str(rec.get("version"))))
                rkey = _ENGINE_ROLE_MAP.get(role_s)
                if rkey:
                    self._apply_device_stage(rkey, "install_verified", "Installation verified")
                return
            if kind == "apply_started":
                rkey = _ENGINE_ROLE_MAP.get(str(rec.get("role")))
                if rkey:
                    self._apply_device_stage(rkey, "apply_started", "Applying package")
                return
            if kind == "device_progress":
                rkey = _ENGINE_ROLE_MAP.get(str(rec.get("role") or ""))
                if rkey:
                    self._apply_device_stage(
                        rkey, str(rec.get("stage") or "stage"),
                        str(rec.get("message") or ""), rec.get("pct"),
                    )
                return
            msg = str(rec.get("message") or "")
            seconds = int(rec.get("elapsed_seconds") or 0)
            zh_msg = _zh_engine_stage(msg)
            with LOCK:
                UP["phase"] = zh_msg + (("（已等待 %ds）" % seconds) if seconds else "")
            low = msg.lower()
            if "installing headset first" in low:
                _update_progress("head", status="checking", status_zh="优先升级中", detail="先升级头戴，再升腕部", pct=12,
                                 headline="第 1 阶段：正在升级头戴设备…")
            elif "waiting for headset ap" in low or "waiting for wrists to reconnect" in low:
                _update_progress(headline="第 2 阶段：头戴已完成，等待热点与腕部重新上线…", summary_detail=zh_msg)
                for wk in ("left", "right"):
                    _update_progress(wk, status="waiting", status_zh="等待热点重连", detail="等待腕部重新关联头戴热点", pct=8)
            elif "in parallel after headset" in low:
                _update_progress(headline="第 3 阶段：正在并行升级左腕与右腕…", summary_detail=zh_msg)
            elif "linked wrist failed:" in low:
                if "left wrist" in low:
                    _update_progress("left", status="error", status_zh="升级失败 ✕", detail=zh_msg)
                if "right wrist" in low:
                    _update_progress("right", status="error", status_zh="升级失败 ✕", detail=zh_msg)
            elif kind == "stage":
                _update_progress(summary_detail=zh_msg)
            if kind == "stage":
                _log(msg)
            return
        if line.startswith("Deployment FAILED:"):
            self.failure = line.split(":", 1)[1].strip()
        elif line.startswith("[deploy] "):
            dmsg = line[len("[deploy] "):].strip()
            with LOCK:
                UP["phase"] = dmsg[:90]
            if dmsg.startswith("失败："):
                self.failure = dmsg[3:].strip()
            elif "上传" in dmsg:
                _update_progress("head", status="uploading", status_zh="上传固件中", detail=dmsg, pct=45, headline="正在上传双目基线固件…")
            elif "安装并核对" in dmsg or "保留 AP/STA" in dmsg:
                _update_progress("head", status="installing", status_zh="写入安装中", detail=dmsg, pct=68, headline="正在写入双目固件…")
            elif "等待设备重启" in dmsg or "自动配置 60fps" in dmsg:
                _update_progress("head", status="rebooting", status_zh="重启恢复中", detail=dmsg, pct=82, headline="头戴正在重启激活…")
            elif "通过性测试" in dmsg or "核对" in dmsg or "验收" in dmsg:
                _update_progress("head", status="verifying", status_zh="服务核验中", detail=dmsg, pct=92)
            elif dmsg.startswith("完成："):
                _update_progress("head", status="done", status_zh="已完成 ✓", detail=dmsg, pct=100)
        _log(line)


@_serialized_package_change
def start(host, password, expected_serial="", expected_wrists=None, package_sha256=None,
          target_kind="bino", upgrade_mode="head_wrists"):
    kind = _normalize_kind(target_kind)
    mode = _normalize_mode(upgrade_mode, kind)
    host = _host_ip(host)
    if kind in ("bino", "six") and expected_wrists is not None and (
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
            "upgrade_mode": mode,
            "pkg": pkg,
            "host": host,
            "serial": "",
            "cur_version": "",
            "progress": {
                "percent": 2,
                "headline": "正在连接并核验目标设备…",
                "detail": "读取设备编号、版本与连接拓扑",
                "devices": [],
            },
        })
    target_fn = _run if kind == "bino" else (_run_six if kind == "six" else _run_yolo)
    threading.Thread(
        target=target_fn,
        args=(host, password, dict(pkg), expected_serial, expected_wrists, mode),
        daemon=True,
    ).start()
    return {"started": True, "host": host, "target_kind": kind, "upgrade_mode": mode}


def _set_phase(msg):
    with LOCK:
        UP["phase"] = msg


def _run(host, password, pkg, expected_serial, expected_wrists, upgrade_mode="head_wrists"):
    if pkg.get("engine") == "native":
        return _run_bino_native(host, password, pkg, expected_serial)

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
        role_labels = {"head": "头戴", "left": "左腕", "right": "右腕", "unknown": "设备"}
        init_devs = []
        for row in before:
            if row.get("serial") and row.get("status") != "missing":
                rk = row.get("role") or "unknown"
                init_devs.append({
                    "key": rk,
                    "label": role_labels.get(rk, rk),
                    "name": row.get("name") or "",
                    "host": row.get("host") or "",
                    "serial": row.get("serial") or "",
                    "status": "checking" if rk == "head" else "pending",
                    "status_zh": "连接核验中" if rk == "head" else "等待头戴完成",
                    "detail": "当前 v%s" % row["version"] if row.get("version") else "已在线",
                    "pct": 6 if rk == "head" else 0,
                })
        headline = "已识别 %d 台设备，将统一执行先头戴后腕部升级" % max(1, len(init_devs))
        _init_progress(init_devs, headline=headline)
        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info["version"]})
        _purge_vendor_modules()
        sys.path.insert(0, host_dir)
        os.environ["ORBBEC_PROGRESS_PROTOCOL"] = "1"
        os.environ["ORBBECCAP_DEVICE_PASSWORD"] = password
        os.chdir(pkg_dir)
        _log("开始升级双目设备 %s（编号 %s），包版本 %s（统一兼容流程）"
             % (host, info.get("name") or "-", pkg.get("version")))
        command = ["binary", "--host", host]
        if info["role"] == "head":
            command.extend(["--expected-serial", info["serial"]])
            if pkg.get("source") == "bundled":
                connected_wrists = {row["serial"] for row in before if row["role"] in ("left", "right") and row["serial"]}
                if expected_wrists is not None and set(expected_wrists) != connected_wrists:
                    raise RuntimeError("连接的腕部已变化，请刷新版本后重新确认")
                command.extend(["--expected-wrists", ",".join(sorted(connected_wrists))])
        elif pkg.get("source") == "bundled":
            command.extend(["--expected-serial", info["serial"]])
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
        check = {"target_kind": "bino", "upgrade_mode": upgrade_mode, "host": host, "version": version,
                 "before": before, "engine_error": error, "verified": verified}
        _set_phase("重新连接设备，复核安装结果")
        _update_progress(headline="正在回读设备实测版本以复核结果…", overall_pct=96)
        _log("正在重新连接设备，复核安装结果")
        state, result = _readback(password, check)
        _finalize_progress_from_result(state, result)
        for row in result["devices"]:
            if row["serial"]:
                _log("%s %s：%s" % (row["role"], row["serial"], row["version"] or "未读到版本"))
    else:
        state = "error"
        result = {"ok": False, "outcome": "error", "target_kind": "bino", "upgrade_mode": upgrade_mode,
                  "host": host, "version": version, "devices": before, "engine_error": error,
                  "reboot_required": "", "readback": False}
        _finalize_progress_from_result(state, result)
    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("安装结果：" + UP["phase"])


def _run_bino_native(host, password, pkg, expected_serial):
    """Deploy a legacy 0.3.x OrbbecCap package (headset-only) using deploy_native.py."""
    pkg_dir = pkg["path"]
    host_dir = os.path.join(pkg_dir, "scripts", "host")
    old_pw = os.environ.get("ORBBECCAP_DEVICE_PASSWORD")
    old_cwd = os.getcwd()
    pipe = _Pipe()
    before = []
    error = ""
    attempted = False
    version = pkg.get("version") or "0.3.42"
    verified = set()
    try:
        if not os.path.isfile(os.path.join(host_dir, "deploy_native.py")):
            raise RuntimeError("经典双目升级包已损坏，缺少 deploy_native.py")
        info = read_versions(host, password, expected_serial=expected_serial, target_kind="bino")
        if info.get("family") == "cybercap2":
            raise RuntimeError("目标设备为六目设备（CyberCap2），拒绝刷入双目固件")
        if info["role"] in ("left", "right"):
            raise RuntimeError("v%s 为经典单头戴固件，不支持直接刷入腕部设备" % version)
        before = [row for row in info["devices"] if row.get("role") in ("head", "unknown")] or info["devices"][:1]
        _init_progress([{
            "key": "head",
            "label": "头戴",
            "name": info.get("name") or "",
            "host": host,
            "serial": info.get("serial") or "",
            "status": "checking",
            "status_zh": "连接核验中",
            "detail": "当前 v%s" % info["version"] if info.get("version") else "已在线",
            "pct": 8,
        }], headline="单头戴模式：正在安装双目基线固件 v%s" % version)
        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info["version"]})
        _purge_vendor_modules()
        sys.path.insert(0, host_dir)
        os.environ["ORBBECCAP_DEVICE_PASSWORD"] = password
        os.chdir(pkg_dir)
        _log("开始升级双目头戴 %s（编号 %s），基线包版本 v%s（单头戴模式）"
             % (host, info.get("name") or "-", version))
        with _redirect(pipe):
            import deploy_native
            attempted = True
            rc = deploy_native.main(["--host", host, "--mode", "binary"])
        pipe.flush()
        if rc:
            error = pipe.failure or ("基线部署脚本返回错误码 %s" % rc)
        elif info.get("serial"):
            verified.add((info["role"], info["serial"]))
    except SystemExit as exc:
        error = (pipe.failure or "部署被中止（码 %s）" % exc.code) if exc.code else ""
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
    finally:
        pipe.flush()
        os.chdir(old_cwd)
        if old_pw is None:
            os.environ.pop("ORBBECCAP_DEVICE_PASSWORD", None)
        else:
            os.environ["ORBBECCAP_DEVICE_PASSWORD"] = old_pw

    if error:
        _log("部署报告：" + error)
    check = None
    if attempted:
        check = {"target_kind": "bino", "upgrade_mode": "head_only", "host": host, "version": version,
                 "before": before, "engine_error": error, "verified": verified}
        _set_phase("重新连接设备，复核安装结果")
        _update_progress(headline="正在回读头戴版本以复核结果…", overall_pct=96)
        state, result = _readback(password, check)
        _finalize_progress_from_result(state, result)
    else:
        state = "error"
        result = {"ok": False, "outcome": "error", "target_kind": "bino", "upgrade_mode": "head_only",
                  "host": host, "version": version, "devices": before, "engine_error": error,
                  "reboot_required": "", "readback": False}
        _finalize_progress_from_result(state, result)
    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("安装结果：" + UP["phase"])


def _wait_six_wrists_online(head_host, password, expected_serial, want_wrists, timeout_seconds=65):
    """Wait until the six-eye headset AP and all expected CyberWrist units are reachable again."""
    want_sns = {w["serial"] for w in want_wrists if w.get("serial")}
    if not want_sns:
        return []
    deadline = time.monotonic() + timeout_seconds
    last_note = ""
    while True:
        try:
            info = read_versions(head_host, password, expected_serial=expected_serial, target_kind="six")
            found = {
                r["serial"]: r for r in info.get("devices", [])
                if r.get("role") in ("left", "right") and r.get("serial") and r.get("status") not in ("missing", "unreachable")
            }
            missing = sorted(want_sns - set(found))
            if not missing:
                return sorted([found[sn] for sn in want_sns], key=lambda r: r.get("role") or "")
            last_note = "等待腕部重连：" + ", ".join(missing)
        except Exception as exc:
            last_note = "等待头戴热点就绪（%s）" % str(exc)[:80]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("六目头戴已完成，但腕部未能在 %ds 内重新上线：%s" % (timeout_seconds, last_note or "超时"))
        _set_phase("%s（剩余 %ds）" % (last_note, int(remaining)))
        time.sleep(min(2.5, remaining))


def _deploy_cyberwrist_over_ssh(head_host, password, wrist_row, wrist_pkg):
    """Deploy a verified CyberWrist tarball to one wrist behind the six-eye headset AP."""
    wrist_ip = wrist_row["host"]
    wrist_sn = wrist_row["serial"]
    wrist_role = wrist_row.get("role") or "left"
    w_label = "左腕" if wrist_role == "left" else ("右腕" if wrist_role == "right" else "腕部")
    pkg_sha = wrist_pkg["sha256"]
    version = wrist_pkg["version"]
    tar_path = wrist_pkg["path"]
    cache_tar = "%s/%s.tar.gz" % (CYBERWRIST_REMOTE_CACHE_DIR, pkg_sha)
    remote_new = "%s.new" % cache_tar

    _update_progress(wrist_role, status="checking", status_zh="连接核验中", detail="经头戴跳板连接 %s" % wrist_ip, pct=15)
    head_client = None
    w_client = None
    reboot_pending = ""
    try:
        head_client, _, _ = open_ssh(
            head_host, password=password, users=("cat", "root", "orbbec"), allow_factory=True, timeout=12
        )
        transport = head_client.get_transport()
        with transport.open_channel("direct-tcpip", (wrist_ip, 22), ("127.0.0.1", 0), timeout=10) as ch:
            w_client, w_user, w_pw = open_ssh(
                wrist_ip, password=password, users=("root", "cat", "orbbec"),
                allow_factory=True, sock=ch, timeout=15
            )
            preflight = f"""set -e
if [ -e /run/cyber-wrist/unified.busy ] || [ -L /run/cyber-wrist/unified.busy ] || [ -e /run/cyber-wrist/recording.active ] || [ -L /run/cyber-wrist/recording.active ]; then
    echo "ERR:腕部 {wrist_ip} 正在录制中，请先停止录制" >&2; exit 11
fi
if [ -f /run/cyber-wrist/recording.state ] && grep -Eq '"active"[[:space:]]*:[[:space:]]*true' /run/cyber-wrist/recording.state 2>/dev/null; then
    echo "ERR:腕部 {wrist_ip} 录制状态未空闲" >&2; exit 11
fi
mkdir -p {shlex.quote(CYBERWRIST_REMOTE_CACHE_DIR)}
rm -f {shlex.quote(remote_new)} 2>/dev/null || true
if [ -f {shlex.quote(cache_tar)} ] && [ "$(sha256sum {shlex.quote(cache_tar)} 2>/dev/null | cut -c1-64)" = {shlex.quote(pkg_sha)} ]; then
    echo "CACHE_HIT=1"
else
    echo "CACHE_HIT=0"
fi
"""
            rc, out, err = exec_cmd(w_client, sudo_script_cmd(preflight, w_user, w_pw), timeout=25)
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or ("腕部 %s 预检失败（码 %s）" % (wrist_ip, rc)))
            cache_hit = "CACHE_HIT=1" in out

            if cache_hit:
                _log("[%s %s] 已缓存相同腕部包（%s...），跳过上传" % (w_label, wrist_ip, pkg_sha[:12]))
                _update_progress(wrist_role, status="installing", status_zh="命中设备缓存", detail="跳过上传，准备安装", pct=60)
            else:
                _log("[%s %s] 正在上传 %s（%.1f MB）..." % (w_label, wrist_ip, os.path.basename(tar_path), wrist_pkg["bytes"] / 1048576.0))
                _update_progress(wrist_role, status="uploading", status_zh="上传固件 0%", detail="经头戴跳板上传腕部固件", pct=20)

                def _on_wprog(sent, tot, pct):
                    _update_progress(
                        wrist_role,
                        status="uploading",
                        status_zh="上传固件 %d%%" % pct,
                        detail="%.1f / %.1f MB" % (sent / 1048576.0, tot / 1048576.0),
                        pct=20 + int(pct * 0.40),
                    )

                sftp_upload(w_client, tar_path, remote_new, on_progress=_on_wprog)
                stage_cmd = f"""set -e
got=$(sha256sum {shlex.quote(remote_new)} 2>/dev/null | cut -c1-64)
if [ "$got" != {shlex.quote(pkg_sha)} ]; then
    rm -f {shlex.quote(remote_new)}
    echo "ERR:腕部 {wrist_ip} 上传校验失败（期望 {pkg_sha[:12]}，实得 $got）" >&2; exit 13
fi
mv -f {shlex.quote(remote_new)} {shlex.quote(cache_tar)}
touch {shlex.quote(cache_tar)}
for f in $(ls -t {shlex.quote(CYBERWRIST_REMOTE_CACHE_DIR)}/*.tar.gz 2>/dev/null | grep -v -x -F {shlex.quote(cache_tar)} | tail -n +3); do rm -f "$f"; done || true
"""
                rc2, out2, err2 = exec_cmd(w_client, sudo_script_cmd(stage_cmd, w_user, w_pw), timeout=35)
                if rc2 != 0:
                    raise RuntimeError(err2.strip() or out2.strip() or ("腕部 %s 远端校验失败" % wrist_ip))

            _update_progress(wrist_role, status="installing", status_zh="写入安装中", detail="正在执行 converge.sh 安装腕部", pct=72)
            _log("[%s %s] 正在解压并执行 CyberWrist converge.sh ..." % (w_label, wrist_ip))
            apply_cmd = f"""set -e
lock=/run/cyber-wrist/deploy.lock
mkdir -p /run/cyber-wrist
n=0
while ! mkdir "$lock" 2>/dev/null; do
    h=$(cat "$lock/pid" 2>/dev/null || true)
    if [ -z "$h" ]; then sleep 1; h=$(cat "$lock/pid" 2>/dev/null || true); fi
    if [ -z "$h" ] || ! kill -0 "$h" 2>/dev/null; then rm -rf "$lock"; continue; fi
    n=$((n+1)); [ "$n" -le 180 ] || {{ echo "ERR:腕部已有升级任务占用锁" >&2; exit 8; }}
    sleep 1
done
echo "$$" > "$lock/pid"
trap 'rm -rf "$lock" /tmp/cwpkg' EXIT INT TERM HUP
rm -rf /tmp/cwpkg
mkdir -p /tmp/cwpkg
echo "{pkg_sha}  {cache_tar}" | sha256sum -c >/dev/null
gzip -dc {shlex.quote(cache_tar)} | tar x -C /tmp/cwpkg
CW_CHANNEL=ssh CW_ALLOW_KERNEL=1 CW_ACTIVE_PACKAGE={shlex.quote(cache_tar)} sh /tmp/cwpkg/scripts/converge.sh --stage /tmp/cwpkg </dev/null
echo "__CW_VER__=$(cat /root/cyberwrist/VERSION 2>/dev/null || true)"
echo "__CW_PENDING__=$(tr '\\n' ',' < /run/cyber-wrist/reboot-pending 2>/dev/null | sed 's/,$//' || true)"
"""
            got_ver = ""

            def _on_wline(line):
                nonlocal got_ver, reboot_pending
                clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
                if not clean:
                    return
                if clean.startswith("__CW_VER__="):
                    got_ver = clean.split("=", 1)[1].strip()
                    return
                if clean.startswith("__CW_PENDING__="):
                    reboot_pending = clean.split("=", 1)[1].strip()
                    return
                if "[converge]" in clean:
                    _update_progress(wrist_role, detail=clean.replace("[converge]", "").strip()[:80])
                _log("[%s %s] %s" % (w_label, wrist_ip, clean))

            rc3, _ = exec_stream(w_client, sudo_script_cmd(apply_cmd, w_user, w_pw), on_line=_on_wline, timeout=420)
            if rc3 != 0:
                try:
                    exec_cmd(w_client, sudo_script_cmd("CW_KEEP_NETWORK=1 /etc/init.d/S99cyberwrist start >/dev/null 2>&1 || true", w_user, w_pw), timeout=15)
                except Exception:
                    pass
                raise RuntimeError("腕部 %s（%s）安装失败，退出码 %s" % (w_label, wrist_ip, rc3))
            if got_ver != version:
                raise RuntimeError("腕部 %s（%s）版本未更新为 v%s（实得：%s）" % (w_label, wrist_ip, version, got_ver or "空"))
            _update_progress(wrist_role, status="done", status_zh="已完成 ✓", detail="已安装 v%s" % version, pct=100)
            return wrist_role, wrist_sn, reboot_pending
    except Exception as exc:
        _update_progress(wrist_role, status="error", status_zh="升级失败 ✕", detail=str(exc)[:100])
        raise
    finally:
        for c in (w_client, head_client):
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass


def _run_six(host, password, pkg, expected_serial, expected_wrists, upgrade_mode="head_wrists"):
    """Deploy CyberCap2 six-eye headset (and optionally linked CyberWrist units in parallel)."""
    from concurrent.futures import ThreadPoolExecutor

    before = []
    error = ""
    attempted = False
    verified = set()
    reboot_required = ""
    pkg_sha = pkg["sha256"]
    version = pkg["version"]
    tar_path = pkg["path"]
    wrist_pkg = pkg.get("wrist_pkg")
    wrist_version = (wrist_pkg or {}).get("version") or ""
    headset_only = upgrade_mode == "head_only"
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

        all_devices = info["devices"]
        wrists_before = []
        if headset_only:
            before = [r for r in all_devices if r.get("role") in ("head", "unknown")] or all_devices[:1]
        else:
            wrists_before = [
                r for r in all_devices
                if r.get("role") in ("left", "right") and r.get("serial") and r.get("status") not in ("missing", "unreachable")
            ]
            if expected_wrists is not None and set(expected_wrists) != {r["serial"] for r in wrists_before}:
                raise RuntimeError("连接的腕部已变化，请刷新版本后重新确认")
            if wrists_before and (not wrist_pkg or not os.path.isfile(wrist_pkg.get("path", ""))):
                raise RuntimeError("缺少六目腕部安装包（cyber-wrist-*.tar.gz），无法执行头戴+腕部联动升级；请使用内置包或切换为「单头戴模式」")
            before = [r for r in all_devices if r.get("role") in ("head", "unknown") or r in wrists_before]

        init_devs = [{
            "key": "six", "label": "六目头戴", "name": info.get("name") or "",
            "host": host, "serial": info.get("serial") or "",
            "status": "checking", "status_zh": "预检中", "detail": "读取设备状态与磁盘空间", "pct": 12,
        }]
        for wr in wrists_before:
            rk = wr.get("role") or "left"
            init_devs.append({
                "key": rk,
                "label": "左腕 (CyberWrist)" if rk == "left" else "右腕 (CyberWrist)",
                "name": wr.get("name") or "",
                "host": wr.get("host") or "",
                "serial": wr.get("serial") or "",
                "status": "pending",
                "status_zh": "等待头戴完成",
                "detail": "当前 v%s" % wr["version"] if wr.get("version") else "已在线",
                "pct": 0,
            })
        headline = ("单头戴模式：正在准备六目头戴升级…" if headset_only
                    else ("第 1 阶段：先升级六目头戴，再并行升级 %d 个腕部" % len(wrists_before)
                          if wrists_before else "头戴+腕部模式（未检测到在线腕部，将升级六目头戴）"))
        _init_progress(init_devs, headline=headline)

        with LOCK:
            UP.update({"serial": info["serial"], "cur_version": info["version"]})
        _log("开始升级六目设备 %s（编号 %s / SN %s），目标版本 %s，模式：%s"
             % (host, info.get("name") or "-", info["serial"], version, "单头戴" if headset_only else "头戴+腕部"))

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
                _update_progress("six", status="installing", status_zh="命中设备缓存", detail="跳过重复传输，准备解压安装", pct=62)
            else:
                _set_phase("上传六目固件包…")
                _log("正在上传 %s（%.1f MB）..." % (os.path.basename(tar_path), pkg["bytes"] / 1048576.0))
                _update_progress("six", status="uploading", status_zh="上传固件 0%", detail="正在经 SFTP 上传六目固件包", pct=18,
                                 headline="正在上传六目固件包…")

                def _on_prog(sent, tot, pct):
                    _set_phase("正在上传六目安装包：%.1f / %.1f MB（%d%%）"
                               % (sent / 1048576.0, tot / 1048576.0, pct))
                    _update_progress("six", status="uploading", status_zh="上传固件 %d%%" % pct,
                                     detail="%.1f / %.1f MB" % (sent / 1048576.0, tot / 1048576.0),
                                     pct=18 + int(pct * 0.44))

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
            _update_progress("six", status="installing", status_zh="写入安装中", detail="正在执行 converge.sh 收敛升级", pct=72,
                             headline="正在设备端解压并安装六目头戴固件…")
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
            else:
                _update_progress("six", status="done", status_zh="已完成 ✓", detail="头戴已写入 v%s" % version, pct=100)
            if reboot_required:
                _log("设备提示需要重启生效：" + reboot_required)
        finally:
            try:
                client.close()
            except Exception:
                pass

        # Phase 2 for Six-Eye head_wrists: wait for AP + wrists online, then deploy CyberWrist in parallel
        if not headset_only and wrists_before and not error:
            _set_phase("头戴已完成，等待热点与下联腕部确认在线…")
            _update_progress(headline="第 2 阶段：等待六目热点与下联腕部在线…")
            for wr in wrists_before:
                _update_progress(wr["role"], status="waiting", status_zh="等待热点确认", detail="确认经头戴 ap0 可达", pct=10)
            online_wrists = _wait_six_wrists_online(host, password, info["serial"], wrists_before, timeout_seconds=65)
            _set_phase("正在并行升级 %d 个六目腕部…" % len(online_wrists))
            _update_progress(headline="第 3 阶段：正在并行升级左/右腕部（v%s）…" % wrist_version)
            _log("开始经头戴 %s 并行升级 %d 个 CyberWrist 腕部（v%s）..." % (host, len(online_wrists), wrist_version))
            with ThreadPoolExecutor(max_workers=len(online_wrists)) as pool:
                futs = [
                    (wr, pool.submit(_deploy_cyberwrist_over_ssh, host, password, wr, wrist_pkg))
                    for wr in online_wrists
                ]
            wrist_errs = []
            for wr, fut in futs:
                try:
                    w_role, w_sn, w_pending = fut.result()
                    verified.add((w_role, w_sn))
                    if w_pending:
                        part = "腕部(%s)需重启生效:%s" % (wr.get("name") or wr["host"], w_pending)
                        reboot_required = (reboot_required + "；" + part) if reboot_required else part
                except Exception as wexc:
                    wrist_errs.append("%s(%s): %s" % (wr.get("name") or wr["host"], wr["host"], wexc))
            if wrist_errs:
                error = "六目头戴已升级，腕部部署异常：" + "；".join(wrist_errs)
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)

    if error:
        _log("部署结果异常：" + error)

    check = None
    if attempted:
        check = {
            "target_kind": "six",
            "upgrade_mode": upgrade_mode,
            "host": host,
            "version": version,
            "wrist_version": wrist_version,
            "before": before,
            "engine_error": error,
            "verified": verified,
            "reboot_required": reboot_required,
        }
        _set_phase("重新读取六目设备版本以核验结果")
        _update_progress("six", status="verifying", status_zh="版本核验中", detail="正在回读已安装版本号", pct=92,
                         headline="正在核验设备版本号…")
        _log("正在回读设备版本...")
        state, result = _readback(password, check)
        _finalize_progress_from_result(state, result)
        for row in result["devices"]:
            if row["serial"]:
                _log("%s %s（%s）：当前版本 %s"
                     % (row["role"], row.get("name") or "-", row["serial"], row["version"] or "未读到"))
    else:
        state = "error"
        result = {
            "ok": False,
            "outcome": "error",
            "target_kind": "six",
            "upgrade_mode": upgrade_mode,
            "host": host,
            "version": version,
            "devices": before,
            "engine_error": error,
            "reboot_required": reboot_required,
            "readback": False,
        }
        _finalize_progress_from_result(state, result)

    with LOCK:
        UP.update({"ended": time.time(), "verification": check})
        _publish_result(state, result)
        _log("六目升级结果：" + UP["phase"])


def _run_yolo(host, password, pkg, expected_serial, _expected_wrists, _upgrade_mode="head_only"):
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
        _init_progress([{
            "key": "yolo", "label": "YOLO 模型", "name": info.get("name") or "",
            "host": host, "serial": info.get("serial") or "",
            "status": "checking", "status_zh": "预检中", "detail": "校验录制状态与已有模型", "pct": 15,
        }], headline="正在准备部署 YOLO 模型…")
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
                _update_progress("yolo", status="verifying", status_zh="摘要一致", detail="跳过上传，直接核验", pct=90)
                verified.add((info["role"], info["serial"]))
            else:
                _set_phase("正在上传 YOLO RKNN 模型…")
                _log("正在上传 %s（%.1f MB）..." % (pkg.get("filename"), pkg["bytes"] / 1048576.0))
                _update_progress("yolo", status="uploading", status_zh="上传模型 0%", detail="正在经 SFTP 上传 RKNN 模型", pct=20,
                                 headline="正在上传 YOLO 模型…")

                def _on_prog(sent, tot, pct):
                    _set_phase("正在上传 YOLO 模型：%.1f / %.1f MB（%d%%）"
                               % (sent / 1048576.0, tot / 1048576.0, pct))
                    _update_progress("yolo", status="uploading", status_zh="上传模型 %d%%" % pct,
                                     detail="%.1f / %.1f MB" % (sent / 1048576.0, tot / 1048576.0),
                                     pct=20 + int(pct * 0.45))

                sftp_upload(client, model_path, remote_tmp, on_progress=_on_prog)

                _set_phase("校验并安装模型到 %s" % REMOTE_MODEL_DST)
                _update_progress("yolo", status="installing", status_zh="写入模型中", detail="校验 SHA-256 并热重启推理服务", pct=78,
                                 headline="正在写入并热加载 YOLO 模型…")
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
        _update_progress("yolo", status="verifying", status_zh="核验模型中", detail="回读设备端 SHA-256", pct=92,
                         headline="正在核验 YOLO 模型安装结果…")
        state, result = _readback(password, check)
        _finalize_progress_from_result(state, result)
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
        _finalize_progress_from_result(state, result)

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
