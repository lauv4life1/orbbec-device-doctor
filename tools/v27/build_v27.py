"""Build unsigned Device Doctor v2.7 APK (universal & arm64-only slim) from v2.6."""
import argparse
import copy
import hashlib
import io
import json
import py_compile
import struct
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

DEAD_HOST_PREFIXES = (
    "assets/upgrade_pkg/scripts/host/hand_model/",
)
DEAD_HOST_FILES = {
    "assets/upgrade_pkg/scripts/host/sync_to_vm.sh",
    "assets/upgrade_pkg/scripts/host/seal_upload_secret.py",
    "assets/upgrade_pkg/scripts/host/sign_release.py",
    "assets/upgrade_pkg/scripts/host/release.ps1",
    "assets/upgrade_pkg/scripts/host/release.sh",
    "assets/upgrade_pkg/scripts/host/gen_mi_headers.py",
    "assets/upgrade_pkg/scripts/host/gen_release_notes.py",
    "assets/upgrade_pkg/scripts/host/gen_sounds.py",
    "assets/upgrade_pkg/scripts/host/gen_voice.py",
    "assets/upgrade_pkg/scripts/host/make_device_sysroot.sh",
}


def update_manifest_version(manifest: bytes, ver_name: str = "2.8", ver_code: int = 18) -> bytes:
    data = bytearray(manifest)
    old_name = "2.6".encode("utf-16le")
    new_name = ver_name.encode("utf-16le")
    if len(new_name) != len(old_name):
        raise ValueError(f"versionName '{ver_name}' must have same length (3 chars) as '2.6'")
    if data.count(old_name) != 1:
        raise ValueError(f"Expected exactly 1 '2.6' in manifest, found {data.count(old_name)}")
    start = data.index(old_name)
    data[start : start + len(old_name)] = new_name

    offset = 8
    resource_ids = ()
    updates = 0
    while offset < len(data):
        kind, header_size, chunk_size = struct.unpack_from("<HHI", data, offset)
        if chunk_size < header_size or header_size < 8:
            raise ValueError("Invalid binary XML chunk")
        if kind == 0x0180:
            count = (chunk_size - header_size) // 4
            resource_ids = struct.unpack_from(f"<{count}I", data, offset + header_size)
        elif kind == 0x0102:
            extension = offset + header_size
            first, stride, count = struct.unpack_from("<HHH", data, extension + 8)
            for index in range(count):
                attr = extension + first + index * stride
                name = struct.unpack_from("<I", data, attr + 4)[0]
                if name < len(resource_ids) and resource_ids[name] == 0x0101021B:
                    old_code = struct.unpack_from("<I", data, attr + 16)[0]
                    if old_code != 16 or data[attr + 15] != 0x10:
                        raise ValueError(f"Unexpected versionCode={old_code}")
                    struct.pack_into("<I", data, attr + 16, ver_code)
                    updates += 1
        offset += chunk_size
    if updates != 1 or offset != len(data):
        raise ValueError(f"Could not update versionCode (updates={updates})")
    return bytes(data)


def compile_py_to_bytes(src_path: Path, dfile: str) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        cfile = Path(td) / (src_path.stem + ".pyc")
        py_compile.compile(str(src_path), cfile=str(cfile), dfile=dfile, doraise=True)
        return cfile.read_bytes()


def rebuild_app_imy(orig_imy_bytes: bytes, py_dir: Path) -> bytes:
    new_entry_pyc = compile_py_to_bytes(py_dir / "android_entry.py", "android_entry.py")
    new_v27_pyc = compile_py_to_bytes(py_dir / "doctor_v27.py", "doctor_v27.py")

    buf = io.BytesIO()
    with ZipFile(io.BytesIO(orig_imy_bytes), "r") as zin, ZipFile(buf, "w", compression=ZIP_DEFLATED) as zout:
        orig_entry = zin.read("android_entry.pyc")
        if new_entry_pyc[:4] != orig_entry[:4]:
            raise RuntimeError(
                f"Python bytecode magic mismatch! host={new_entry_pyc[:4].hex()} vs Chaquopy={orig_entry[:4].hex()}. "
                "Must invoke build_v27.py with Python 3.13."
            )
        for info in zin.infolist():
            if info.filename in ("android_entry.pyc", "doctor_v27.pyc"):
                continue
            zout.writestr(info, zin.read(info.filename))
        for fname, data in (("android_entry.pyc", new_entry_pyc), ("doctor_v27.pyc", new_v27_pyc)):
            zi = ZipInfo(fname, date_time=(2026, 12, 10, 0, 0, 0))
            zi.compress_type = ZIP_DEFLATED
            zout.writestr(zi, data)
    return buf.getvalue()


def should_drop_entry(name: str, arm64_only: bool) -> bool:
    # Old APK signature entries (re-generated cleanly by apksigner)
    if name in ("META-INF/MANIFEST.MF", "META-INF/ANDROIDD.SF", "META-INF/ANDROIDD.RSA"):
        return True
    # #07: Dead leftover cache directory (47.5 MB duplicate of upgrade_pkg_six & yolo_pkg)
    if name.startswith("assets/upgrade/"):
        return True
    # #09: Dead host-side ML eval / training / release scripts
    if name in DEAD_HOST_FILES or any(name.startswith(p) for p in DEAD_HOST_PREFIXES):
        return True
    # #08: Optional x86_64 strip for arm64-only phone release
    if arm64_only and "x86_64" in name:
        return True
    return False


def build(base_apk: Path, dex_path: Path, web_dir: Path, py_dir: Path, output_apk: Path, arm64_only: bool, ver_name: str = "2.8", ver_code: int = 18):
    dex_bytes = dex_path.read_bytes()
    output_apk.parent.mkdir(parents=True, exist_ok=True)
    if output_apk.exists():
        output_apk.unlink()

    with ZipFile(base_apk, "r") as base:
        new_imy = rebuild_app_imy(base.read("assets/chaquopy/app.imy"), py_dir)
        new_imy_sha1 = hashlib.sha1(new_imy).hexdigest()

        build_json = json.loads(base.read("assets/chaquopy/build.json").decode("utf-8"))
        build_json["assets"]["app.imy"] = new_imy_sha1
        if arm64_only:
            build_json["assets"] = {k: v for k, v in build_json["assets"].items() if "x86_64" not in k}
        new_build_json_bytes = json.dumps(build_json, indent=4).encode("utf-8")

        dropped_count = 0
        dropped_bytes = 0
        written_web = set()
        with ZipFile(output_apk, "w") as target:
            for entry in base.infolist():
                name = entry.filename
                if should_drop_entry(name, arm64_only):
                    dropped_count += 1
                    dropped_bytes += entry.compress_size
                    continue

                if name == "AndroidManifest.xml":
                    content = update_manifest_version(base.read(entry), ver_name=ver_name, ver_code=ver_code)
                elif name == "classes.dex":
                    content = dex_bytes
                elif name == "assets/chaquopy/app.imy":
                    content = new_imy
                elif name == "assets/chaquopy/build.json":
                    content = new_build_json_bytes
                elif name.startswith("assets/web/"):
                    rel_web = name.removeprefix("assets/web/")
                    written_web.add(rel_web)
                    local_file = web_dir / rel_web
                    content = local_file.read_bytes() if local_file.is_file() else base.read(entry)
                else:
                    content = base.read(entry)

                info = copy.copy(entry)
                info.extra = b""
                info.flag_bits &= ~0x08
                if info.compress_type == ZIP_STORED:
                    alignment = 16384 if name.endswith(".so") else 4
                    position = target.fp.tell() + 30 + len(name.encode("utf-8"))
                    if position % alignment:
                        padding = (-position - 6) % alignment
                        info.extra = struct.pack("<HHH", 0xD935, padding + 2, alignment) + bytes(padding)
                target.writestr(info, content)

            # 添加 assets/web/ 中新增的文件（如 wrist_player.html）
            for local_file in sorted(web_dir.rglob("*")):
                if not local_file.is_file():
                    continue
                rel_web = local_file.relative_to(web_dir).as_posix()
                if rel_web in written_web:
                    continue
                zi = ZipInfo(f"assets/web/{rel_web}", date_time=(2026, 12, 11, 0, 0, 0))
                zi.compress_type = ZIP_DEFLATED
                target.writestr(zi, local_file.read_bytes())

    sz_mb = output_apk.stat().st_size / (1024 * 1024)
    print(f"Built {output_apk.name}: {sz_mb:.2f} MB (dropped {dropped_count} entries, saved ~{dropped_bytes/1048576:.2f} MB compressed, app.imy sha1={new_imy_sha1[:12]})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", type=Path, required=True)
    ap.add_argument("--dex", type=Path, required=True)
    ap.add_argument("--web", type=Path, required=True)
    ap.add_argument("--py", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--arm64-only", action="store_true")
    ap.add_argument("--version-name", default="2.9")
    ap.add_argument("--version-code", type=int, default=19)
    args = ap.parse_args()
    build(args.base, args.dex, args.web, args.py, args.out, args.arm64_only, args.version_name, args.version_code)


if __name__ == "__main__":
    main()
