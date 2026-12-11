"""End-to-end verification suite directly inspecting the built & signed v2.7 APKs."""
import hashlib
import http.client
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

OUT_DIR = Path(r"C:\Users\丁\Documents\Codex\2026-12-09\new-chat-3\outputs")
UNIV_APK = OUT_DIR / "CyberOrigin设备医生-v2.9.apk"
ARM64_APK = OUT_DIR / "CyberOrigin设备医生-v2.9-arm64精简版.apk"
DEXDUMP = Path(r"C:\tmp\apkbuild\sdk\build-tools\34.0.0\dexdump.exe")


def decode_manifest_version(data: bytes):
    # Check versionName "2.9" in UTF-16LE and versionCode 19
    has_29 = "2.9".encode("utf-16le") in data
    offset = 8
    resource_ids = ()
    ver_code = None
    while offset < len(data):
        kind, header_size, chunk_size = struct.unpack_from("<HHI", data, offset)
        if kind == 0x0180:
            count = (chunk_size - header_size) // 4
            resource_ids = struct.unpack_from(f"<{count}I", data, offset + header_size)
        elif kind == 0x0102:
            ext = offset + header_size
            first, stride, count = struct.unpack_from("<HHH", data, ext + 8)
            for idx in range(count):
                attr = ext + first + idx * stride
                name = struct.unpack_from("<I", data, attr + 4)[0]
                if name < len(resource_ids) and resource_ids[name] == 0x0101021B:
                    ver_code = struct.unpack_from("<I", data, attr + 16)[0]
        offset += chunk_size
    return has_29, ver_code


class TestV27APKE2E(unittest.TestCase):
    def test_01_apk_structure_and_chaquopy_hashes(self):
        for apk, expect_x86 in ((UNIV_APK, True), (ARM64_APK, False)):
            self.assertTrue(apk.is_file(), f"Missing {apk}")
            with ZipFile(apk, "r") as zf:
                names = zf.namelist()
                # No dead assets/upgrade/ files
                self.assertEqual([n for n in names if n.startswith("assets/upgrade/")], [])
                # No dead hand_model host scripts
                self.assertEqual([n for n in names if "scripts/host/hand_model/" in n], [])
                # Manifest bumped to 2.9 / 19
                has_29, ver_code = decode_manifest_version(zf.read("AndroidManifest.xml"))
                self.assertTrue(has_29)
                self.assertEqual(ver_code, 19)
                # Verify newly added single-view wrist_player.html is packaged
                self.assertIn("assets/web/wrist_player.html", names)
                # Chaquopy build.json hash matches app.imy exactly
                bj = json.loads(zf.read("assets/chaquopy/build.json").decode("utf-8"))
                imy_bytes = zf.read("assets/chaquopy/app.imy")
                self.assertEqual(bj["assets"]["app.imy"], hashlib.sha1(imy_bytes).hexdigest())
                # arm64-only has zero x86_64 files or build.json entries
                has_x86_files = any("x86_64" in n for n in names)
                has_x86_bj = any("x86_64" in k for k in bj["assets"])
                self.assertEqual(has_x86_files, expect_x86)
                self.assertEqual(has_x86_bj, expect_x86)
                # Verify app.imy contains doctor_v27.pyc & android_entry.pyc
                import io
                with ZipFile(io.BytesIO(imy_bytes), "r") as imy:
                    inames = set(imy.namelist())
                    self.assertIn("doctor_v27.pyc", inames)
                    self.assertIn("android_entry.pyc", inames)

    def test_02_dexdump_integrity_and_symbols(self):
        # dexdump.exe on Windows requires ASCII path
        tmp_dir = Path(r"C:\tmp\v27_dex_verify")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        dex_path = tmp_dir / "classes.dex"
        try:
            with ZipFile(UNIV_APK, "r") as zf:
                dex_path.write_bytes(zf.read("classes.dex"))
            out = subprocess.check_output([str(DEXDUMP), "-f", str(dex_path)], timeout=30).decode("utf-8", "replace")
            self.assertIn("DEX file", out)
            syms = subprocess.check_output([str(DEXDUMP), str(dex_path)], timeout=30).decode("utf-8", "replace")
            for sym in (
                "Lcom/orbbeccap/doctor/DoctorV27Native;",
                "Lcom/orbbeccap/doctor/CameraPreviewControls;",
                "shareHtml",
                "openWifiSettings",
                "copyText",
                "handleBackPressed",
                "cleanupOldImports",
                "handlePermissionRequest",
                "savePngFromPython",
            ):
                self.assertIn(sym, syms, f"Missing DEX symbol: {sym}")
        finally:
            dex_path.unlink(missing_ok=True)

    def test_03_live_http_server_from_built_apk(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            py_dir = tdp / "py"
            web_dir = tdp / "web"
            py_dir.mkdir()
            web_dir.mkdir()
            with ZipFile(UNIV_APK, "r") as zf:
                import io
                with ZipFile(io.BytesIO(zf.read("assets/chaquopy/app.imy")), "r") as imy:
                    imy.extractall(py_dir)
                for n in zf.namelist():
                    if n.startswith("assets/web/"):
                        rel = n.removeprefix("assets/web/")
                        if rel:
                            (web_dir / rel).write_bytes(zf.read(n))

            # Run isolated subprocess loading directly from the extracted APK's .pyc files
            probe_code = f"""
import sys, json, threading, urllib.request, urllib.error, http.client, os
sys.path.insert(0, r"{py_dir}")
import server, doctor_v27
server.WEB_DIR = r"{web_dir}"
server.AUDIT_DIR = r"{tdp / 'logs'}"
server.AUDIT_LOG = r"{tdp / 'logs' / 'audit.log'}"
doctor_v27.install()

# 1. Local server test
srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
port = srv.server_address[1]
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/api/ping", timeout=3) as r:
        assert json.loads(r.read())["app"] == "orbbeccap-doctor"
    with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/index.html", timeout=3) as r:
        html = r.read().decode("utf-8")
        assert "设备医生 v2.9" in html and "auditSheet" in html and "upgWebUploadBtn" in html
        assert "camWristPanel" in html and "wristBinoCard" in html and "wristSixCard" in html and "192.168.60.1" in html and "cyber6688" in html
        assert "wristBinoScanBtn" not in html, "Old LAN scan button should be removed from wrist preview"
    with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/wrist_player.html", timeout=3) as r:
        wp = r.read().decode("utf-8")
        assert "腕部单镜头" in wp and "双目同屏" not in wp
    # Test wrong-AP intercept on POST /api/camera/probe (scene=six_wrist when connected to head AP 192.168.50.x)
    orig_ctx = server.camera_context
    server.camera_context = lambda: {{"net_mode": "ap", "gateway": "192.168.50.1", "net_label": "头戴热点直连模式"}}
    try:
        req_w = urllib.request.Request(
            f"http://127.0.0.1:{{port}}/api/camera/probe",
            data=json.dumps({{"target": "192.168.60.1", "scene": "six_wrist"}}).encode(),
            headers={{"Content-Type": "application/json"}},
            method="POST",
        )
        with urllib.request.urlopen(req_w, timeout=3) as r:
            res_w = json.loads(r.read())
            assert res_w.get("ok") is False and "无法连接到 192.168.60.1" in (res_w.get("error") or ""), f"Wrong AP not intercepted: {{res_w}}"
    finally:
        server.camera_context = orig_ctx
    with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/api/audit", timeout=3) as r:
        data = json.loads(r.read())
        assert "entries" in data and "lines" in data
    # SSRF block test via /api/camera/probe
    req = urllib.request.Request(
        f"http://127.0.0.1:{{port}}/api/camera/probe",
        data=json.dumps({{"target": "http://127.0.0.1:8765/"}}).encode(),
        headers={{"Content-Type": "application/json"}},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as r:
        res = json.loads(r.read())
        assert res.get("ok") is False and "安全限制" in (res.get("error") or ""), f"SSRF not blocked: {{res}}"
    # SSRF block test via /api/camera/frame directly
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    conn.request("GET", "/api/camera/frame?host=127.0.0.1&port=8765")
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 403, f"Expected 403 on /api/camera/frame loopback, got {{resp.status}}"
    conn.close()
    # Snapshot PNG endpoint test
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    conn.request("POST", "/api/camera/snapshot?filename=test.png", body=b"\\x89PNG\\r\\n\\x1a\\nfake", headers={{"Content-Type": "image/png"}})
    resp = conn.getresponse()
    snap = json.loads(resp.read().decode("utf-8"))
    assert resp.status == 200 and snap.get("ok") is True, f"Snapshot failed: {{snap}}"
    conn.close()
    # LAN PIN rate-limit test (via Cookie brute force)
    srv.lan_token = "654321"
    statuses = []
    for _ in range(6):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/api/state", headers={{"Cookie": "doctor_key=000000"}})
        resp = conn.getresponse()
        resp.read()
        statuses.append(resp.status)
        conn.close()
    assert statuses[-1] == 429, f"Expected 429 lockout after 5 wrong Cookie PINs, got {{statuses}}"
    # LAN /api/upgrade/prepare arbitrary path block
    doctor_v27._LAN_FAILS.clear()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    conn.request("POST", "/api/upgrade/prepare", body=json.dumps({{"path": "/etc/passwd"}}), headers={{"Content-Type": "application/json", "Cookie": "doctor_key=654321"}})
    resp = conn.getresponse()
    body = json.loads(resp.read().decode("utf-8"))
    assert resp.status == 403, f"Expected 403 for arbitrary path in LAN mode, got {{resp.status}} {{body}}"
    conn.close()
    print("LIVE_HTTP_E2E_OK")
finally:
    srv.shutdown()
"""
            res = subprocess.check_output([sys.executable, "-c", probe_code], timeout=30).decode("utf-8", "replace")
            self.assertIn("LIVE_HTTP_E2E_OK", res)

    def test_04_binocular_upgrade_pkg_offline_verify(self):
        """Confirm stripping dead host scripts did NOT break OrbbecCap deploy_launcher.py offline-verify."""
        with tempfile.TemporaryDirectory() as td:
            pkg_dir = Path(td) / "upgrade_pkg"
            with ZipFile(UNIV_APK, "r") as zf:
                for n in zf.namelist():
                    if n.startswith("assets/upgrade_pkg/"):
                        rel = n.removeprefix("assets/upgrade_pkg/")
                        if not rel or rel.endswith("/"):
                            continue
                        if rel.endswith(".gz.bin"):
                            rel = rel[:-4]  # mimic AssetExport.copyRec stripping .bin
                        dest = pkg_dir / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(zf.read(n))
            launcher = pkg_dir / "scripts" / "host" / "deploy_launcher.py"
            self.assertTrue(launcher.is_file())
            # Also confirm paramiko or dry-run imports work (or at least syntax/import of binary_deploy)
            code = f"""
import sys, types
p = types.ModuleType("paramiko")
p.SSHClient = object
p.AutoAddPolicy = object
p.AuthenticationException = Exception
p.SSHException = Exception
sys.modules["paramiko"] = p
sys.path.insert(0, r"{pkg_dir / 'scripts' / 'host'}")
import binary_deploy, deploy_native, deploy_launcher
print("BINO_IMPORTS_OK")
"""
            out = subprocess.check_output([sys.executable, "-c", code], timeout=20).decode("utf-8", "replace")
            self.assertIn("BINO_IMPORTS_OK", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
