"""Automated unit & integration tests for doctor_v27.py against the real v2.6 .pyc modules."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

APP_PY = r"C:\Users\丁\.gemini\antigravity\brain\75b8dfca-2d5c-45b0-b7aa-a46251ee1a96\scratch\app_py"
V27_PY = r"C:\Users\丁\Documents\Codex\2026-12-09\new-chat-3\work\v27\py"
sys.path.insert(0, V27_PY)
sys.path.insert(0, APP_PY)

import doctor_core
import server
import upgrade
import doctor_v27

doctor_v27.install()


class FakeSSH:
    def __init__(self, responder):
        self.responder = responder
        self.commands = []

    def exec_command(self, cmd, timeout=30):
        self.commands.append(cmd)
        out = self.responder(cmd)
        return (None, _FakeStream(out.encode("utf-8")), _FakeStream(b""))


class _FakeStream:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class TestDoctorV27(unittest.TestCase):
    def test_six_head_healthy_and_faulty(self):
        # 1) Faulty six-eye headset: 1 service down, 1 cam missing, year 2025 (<2026), temp 85°C, battery 12%
        def resp_faulty(cmd):
            if "HAS_CC_VER=1" in cmd:
                return "COMPAT=rockchip,rk3576\nHAS_CC_VER=1\nHAS_CC_ID=1\n"
            if "dateiso:" in cmd:
                return "Linux rk3576\nuptime: 3665.2 100.0\nloadavg: 0.42 0.35 0.20\ndateiso: 2025-01-15 08:00:00\n"
            if "/product/serial_number" in cmd:
                return "serial: CC20260001\ncpu_sn: ABC123\n"
            if "device_id.json" in cmd:
                return 'PATH=/etc/cyber-cap/device_id.json\n{"readable_name":"CC012","device_id":"11111111-2222-3333-4444-555555555555","serial_id":"CC20260001"}'
            if "installed_version" in cmd:
                return "installed: 2.6.99\n"
            if "systemctl is-active" in cmd:
                return (
                    "cybercap-hardware-interface=active\n"
                    "cybercap-video-recording=inactive\n"
                    "cybercap-health-monitor=active\n"
                    "cybercap-update-manager=active\n"
                )
            if "/dev/video_front" in cmd:
                return "/dev/video_front=OK(/dev/video0)\n/dev/video_down=OK(/dev/video2)\n/dev/video_side=MISSING\n---\n"
            if "hand_yolo.rknn" in cmd:
                sha = "a" * 64
                return f"exists=yes\n{sha}  /var/lib/cyber-cap/ml_models/hand_yolo.rknn\n---\nexpected={sha}\n"
            if "df -m /data" in cmd:
                return "/dev/mmcblk1p1 on /data type ext4\n---\nFilesystem 1M-blocks Used Available\n/dev/mmcblk1p1 60000 10000 50000\n---\nFilesystem 1M-blocks Used Available\n/dev/root 16000 4000 12000\n"
            if "recording.active" in cmd:
                return 'active_flag=no\n{"active":false}'
            if "time_synced" in cmd:
                return "time_synced=absent\nclock_sync=present\npostdeploy=present\n"
            if "/proc/asound/cards" in cmd:
                return " 0 [rockchiprk809  ]: rk809\n"
            if "@@TEMP" in cmd:
                return "@@TEMP\nsoc-thermal=85200\n@@BAT\nbat0 cap=12 status=Discharging\n@@WIFI\nsignal: -82 dBm\n@@NPU\nnpu_freq=800000000\n@@VIDEO\n/dev/video0\n@@END\n"
            return ""

        c = FakeSSH(resp_faulty)
        D, sec = doctor_core.collect(c)
        self.assertEqual(D, "/etc/cyber-cap")
        diag = doctor_core.diagnose("192.168.50.1", D, sec)
        d = diag.as_dict()
        self.assertEqual(d["device"]["family"], "cybercap2")
        self.assertEqual(d["device"]["id_name"], "CC012")
        self.assertEqual(d["device"]["version"], "2.6.99")
        self.assertEqual(d["device"]["temp_c"], 85.2)
        self.assertEqual(d["device"]["battery_pct"], 12)
        self.assertEqual(d["device"]["wifi_rssi"], -82)
        self.assertEqual(d["device"]["npu_mhz"], 800)
        self.assertTrue(d["device"]["has_postdeploy"])
        fids = {f.get("id") or f.get("fid") for f in d["findings"]}
        for expected in ("six_services_down", "six_cameras_missing", "time_bad", "thermal_high", "battery_low", "wifi_weak"):
            self.assertIn(expected, fids)
        # Verify HTML report rendering works cleanly on six-eye Diagnosis!
        html = doctor_core.render_html(diag)
        self.assertIn("CC012", html)
        self.assertIn("six_services_down" if False else "六目核心服务未运行", html)

    def test_cyberwrist_diagnosis_and_repairs(self):
        def resp_cw(cmd):
            if "HAS_CW_DIR=1" in cmd:
                return "COMPAT=rockchip,rv1106\nHAS_CW_DIR=1\nHAS_CW_INIT=1\n"
            if "dateiso:" in cmd:
                return "Linux rv1106\nuptime: 600.0 100.0\nloadavg: 0.10 0.10 0.10\ndateiso: 2026-12-09 12:00:00\n"
            if "/product/serial_number" in cmd:
                return "serial: CW0009\n"
            if "device_id.json" in cmd:
                return '{"readable_name":"CWL009","device_id":"11111111-2222-3333-4444-555555555555","serial_id":"CW0009"}'
            if "PACKAGE_META" in cmd:
                return "installed: 1.8.92\n"
            if "S99cyberwrist status" in cmd:
                return "cyberwrist_pipeline running\ncyberwrist_hwctl running\ncyberwrist_health running\n"
            if "lsmod" in cmd:
                return "8821cs 12345 0\n"  # missing cw_fsync_gpio!
            if "yolov8n.rknn" in cmd:
                sha = "b" * 64
                return f"exists=yes\n{sha}  /root/cyberwrist/models/yolov8n.rknn\nexpected={sha}\n"
            if "rm -f /run/cyber-wrist/unified.busy" in cmd:
                return "CLEARED\n"
            if "unified.busy" in cmd:
                return 'busy=yes\n{"active":false}\npostdeploy=present\n'
            if "df -m" in cmd:
                return "/dev/mmcblk0p1 /mnt/sdcard\n---\nFilesystem 1M-blocks Used Available\n/dev/mmcblk0p1 8000 1000 7000\n"
            if "@@TEMP" in cmd:
                return "@@TEMP\ncpu=48000\n@@BAT\n@@WIFI\n@@NPU\n@@VIDEO\n@@END\n"
            if "date -u -s" in cmd:
                return "TIME_SET_OK\n2026-12-09 16:00:00\n"
            return ""

        c = FakeSSH(resp_cw)
        D, sec = doctor_core.collect(c)
        self.assertEqual(D, "/root/cyberwrist")
        diag = doctor_core.diagnose("192.168.60.1", D, sec)
        d = diag.as_dict()
        self.assertEqual(d["device"]["family"], "cyberwrist")
        self.assertEqual(d["device"]["role_name"], "六目左腕 (CyberWrist)")
        fids = {f.get("id") or f.get("fid") for f in d["findings"]}
        self.assertIn("cw_fsync_missing", fids)
        self.assertIn("cw_busy_stale", fids)
        html = doctor_core.render_html(diag)
        self.assertIn("CWL009", html)

        # Test new RepairEngine actions
        eng = doctor_core.RepairEngine(c, diag)
        ok, msg = eng.run("cw_clear_busy")
        self.assertTrue(ok, msg)
        ok2, msg2 = eng.run("phone_time_sync")
        self.assertTrue(ok2, msg2)

    def test_ssrf_guard(self):
        # Private LAN & emulator host must pass
        self.assertEqual(server._parse_camera_target("192.168.50.1")["host"], "192.168.50.1")
        self.assertEqual(server._parse_camera_target("http://10.0.2.2:18762/")["host"], "10.0.2.2")
        self.assertEqual(server._parse_camera_target("172.16.1.5")["host"], "172.16.1.5")
        # Loopback, unspecified, IPv4-mapped loopback, localhost.local, and public IPs must be blocked!
        for bad in ("127.0.0.1", "http://127.0.0.1:8765/", "localhost", "localhost.local", "0.0.0.0", "[::]", "[::ffff:127.0.0.1]", "8.8.8.8", "http://1.1.1.1/"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                server._parse_camera_target(bad)

    def test_verifier_regressions(self):
        # 1) All 7 new fixes must be in server.REPAIR_WHITELIST
        for k in ("phone_time_sync", "six_restart_services", "six_udev_reload", "six_mount_data", "six_clean_logs", "cw_restart", "cw_clear_busy"):
            self.assertIn(k, server.REPAIR_WHITELIST)
        # 2) Offline time sync must fail if date -u -s returns TIME_SET_FAIL even when year >= 2026
        c_fail = FakeSSH(lambda cmd: "TIME_SET_FAIL\n2026-12-09 12:00:00\n")
        eng = doctor_core.RepairEngine(c_fail, MagicMock())
        ok, _ = eng.run("phone_time_sync")
        self.assertFalse(ok)
        # 3) CyberWrist sd_mounted must be False when mount is empty and df stderr mentions /mnt/sdcard
        sec = {
            "_V27_FAMILY": "cyberwrist",
            "SYS": "uptime: 10 10\nloadavg: 0.1 0.1 0.1\ndateiso: 2026-12-09 12:00:00",
            "PRODUCT": "serial: CW1",
            "IDJSON": '{"readable_name":"CWL001","device_id":"11111111-2222-3333-4444-555555555555","serial_id":"CW1"}',
            "VERSION": "installed: 1.8.92",
            "SERVICES": "cyberwrist_pipeline cyberwrist_hwctl cyberwrist_health",
            "MODULES": "cw_fsync_gpio 123",
            "YOLO": "exists=yes",
            "STORAGE": "\n---\ndf: /mnt/sdcard: No such file or directory\n",
            "RECSTATE": "busy=no",
            "HW_V27": "",
        }
        diag = doctor_core.diagnose("192.168.60.1", "/root/cyberwrist", sec)
        self.assertFalse(diag.device["sd_mounted"])

    def test_precheck_battery_enrichment(self):
        with patch.object(doctor_v27, "_read_remote_battery", return_value=(14, "Discharging")):
            # Verify enrichment helper behavior directly on wrapped precheck via mocked device_versions
            with patch("upgrade.read_versions", return_value={"host": "192.168.50.1", "serial": "SN1", "devices": [{"role": "head", "family": "cybercap2", "version": "2.6.98"}]}):
                res = upgrade.precheck("192.168.50.1", "cyber2077", target_kind="six")
                self.assertEqual(res.get("battery_pct"), 14)
                self.assertIn("14%", res.get("battery_warning", ""))

    def test_wrist_preview_topology_and_guards(self):
        # 1) camera_context detects 192.168.60.x as wrist_ap
        with patch.object(doctor_core, "local_ipv4_details", return_value=[("wlan0", "192.168.60.15", 24)]):
            ctx = server.camera_context()
            self.assertEqual(ctx["net_mode"], "wrist_ap")
            self.assertEqual(ctx["gateway"], "192.168.60.1")

        # 2) No Wi-Fi -> exact Chinese error
        ctx_none = {"net_mode": "none", "net_label": "未检测到 Wi-Fi"}
        r_none = doctor_v27._enrich_camera_probe_by_scene({"ok": False}, "six_wrist", "192.168.60.1", ctx_none)
        self.assertEqual(r_none["error_code"], "no_wifi")
        self.assertIn("cyber6688", r_none["error"])

        # 3) Wrong AP (connected to headset 192.168.50.x) trying six_wrist -> exact error
        ctx_head = {"net_mode": "ap", "gateway": "192.168.50.1"}
        r_wrong = doctor_v27._enrich_camera_probe_by_scene({"ok": False}, "six_wrist", "192.168.60.1", ctx_head)
        self.assertEqual(r_wrong["error_code"], "six_wrist_unreachable")
        self.assertIn("无法连接到 192.168.60.1", r_wrong["error"])
        self.assertIn("192.168.50.1", r_wrong["error"])

        # 4) Binocular wrist reachable but not recording -> recording_blocked=True & exact hint
        ctx_wrist = {"net_mode": "wrist_ap", "gateway": "192.168.60.1"}
        r_bino = doctor_v27._enrich_camera_probe_by_scene({"ok": True, "recording": False, "url": "http://192.168.60.1/"}, "bino_wrist", "192.168.60.1", ctx_wrist)
        self.assertTrue(r_bino.get("recording_blocked"))
        self.assertIn("请确认已成功下发录制任务", r_bino["hint"])

        # 5) Six-eye wrist direct connect (no recording task required)
        r_six = doctor_v27._enrich_camera_probe_by_scene({"ok": True, "recording": False, "url": "http://192.168.60.1/"}, "six_wrist", "192.168.60.1", ctx_wrist)
        self.assertFalse(r_six.get("recording_blocked", False))
        self.assertIn("无需下发录制任务", r_six["hint"])

        # 6) Binocular wrist task dispatch via mocked SSH
        fake_client = MagicMock()
        with patch.object(server, "camera_context", return_value=ctx_wrist), \
             patch("ssh_common.open_ssh", return_value=(fake_client, "root", "cyber2077")), \
             patch("ssh_common.exec_cmd", return_value=(0, "STARTED_OK\n", "")):
            res_start = doctor_v27._bino_wrist_record_control("192.168.60.1", "cyber2077", action="start")
            self.assertTrue(res_start["ok"])
            self.assertTrue(res_start["recording"])
        # 7) Stop returns ok=False when command fails (rc!=0)
        with patch.object(server, "camera_context", return_value=ctx_wrist), \
             patch("ssh_common.open_ssh", return_value=(fake_client, "root", "cyber2077")), \
             patch("ssh_common.exec_cmd", return_value=(1, "", "sudo error")):
            res_stop = doctor_v27._bino_wrist_record_control("192.168.60.1", "cyber2077", action="stop")
            self.assertFalse(res_stop["ok"])
        # 8) SSRF error is preserved (not masked by bino_wrist message)
        r_ssrf = doctor_v27._enrich_camera_probe_by_scene({"ok": False, "error": "出于安全限制，实时镜头仅允许访问局域网/设备私网地址"}, "bino_wrist", "127.0.0.1", ctx_wrist)
        self.assertEqual(r_ssrf["error_code"], "invalid_or_blocked_target")
        self.assertIn("安全限制", r_ssrf["error"])

    def test_binocular_orbbec_diagnosis_no_fid_crash_and_leading_zero_identity(self):
        # 1) Real binocular orig_diagnose path must NOT raise AttributeError: 'Finding' has no attribute 'fid'
        #    AND valid leading-zero device OC001 with ls -l No such file noise must NOT trigger identity_missing!
        sec = {
            "_V27_FAMILY": "orbbec",
            "SYS": "Linux\nuptime: 500 100\nloadavg: 0.2 0.2 0.2\ndate: Fri Dec 11 2026\ndateiso: 2026-12-11 10:00:00",
            "PRODUCT": "serial: 0001A2B3\ntype = 0",
            "IDENT": "verified ok",
            "IDJSON": 'idfile: /customer/cyber-cap/device_id.json\n{"readable_name":"OC001","device_id":"11111111-2222-3333-4444-555555555555","serial_id":"1A2B3"}\n---\nls: /etc/cyber-cap/device_id.json: No such file or directory',
            "VERSION": 'current: /customer/orbbeccap/0.4.19\nmanifest: "version": "0.4.19"',
            "PROC": "123 root ego_capd\n124 root orbbeccap",
            "AUDIODEV": "0 [card0]: soc\npcm0p: state: RUNNING",
            "MODULES": "orbbec_pcm_ampfix loaded=yes src=abc pkg=abc\norbbec_frameclock loaded=yes\norbbec_imuclock loaded=yes",
            "CONFIG": '{"play_command": ""}',
            "MUTE": "ls: /tmp/orbbeccap/buzzer_mute: No such file or directory\n---",
            "PLAYBACK": "放音 MI_AO 0\n---",
            "SOUNDFILES": "current_sounds: 12",
            "RECSTATE": "capd_sock: present\nrecording_active: absent\nrec_key_pending: absent",
            "SD": "/dev/mmcblk0p1 on /mnt/sdcard\n---\n/dev/mmcblk0p1 32G 2G 30G\n---",
            "TIME": "2026\n---\ntime_synced: absent",
            "HW_V27": "@@TEMP\ncpu=45000\n@@BAT\n@@WIFI\n@@NPU\n@@VIDEO\n@@END\n",
        }
        diag = doctor_core.diagnose("192.168.2.143", "/customer/orbbeccap", sec)
        fids = [doctor_v27._finding_id(f) for f in diag.findings]
        self.assertNotIn("identity_missing", fids)
        self.assertEqual(diag.device["id_name"], "OC001")
        self.assertEqual(diag.device["identity"], "通过")
        # Leading-zero serial normalization
        self.assertEqual(doctor_v27._norm_sn("0001A2B3"), doctor_v27._norm_sn("1A2B3"))
        self.assertFalse(doctor_v27._is_placeholder_name("OC001"))
        self.assertFalse(doctor_v27._is_placeholder_name("OWL005"))
        self.assertTrue(doctor_v27._is_placeholder_name("OC000"))
        self.assertTrue(doctor_v27._is_placeholder_name("CC000"))
        # time_unsynced must get phone_time_sync fix without crashing on Finding.id
        ts_findings = [f for f in diag.findings if doctor_v27._finding_id(f) == "time_unsynced"]
        self.assertTrue(ts_findings)
        self.assertIn("phone_time_sync", [fx.key for fx in ts_findings[0].fixes])

    def test_job_repair_reorders_reboot_last_and_skips_recheck(self):
        executed = []
        collect_called = []

        class FakeDiag:
            def as_dict(self):
                return {"score": 88, "findings": []}

        class FakeEngine:
            def __init__(self, client, diag):
                pass
            def available(self, key):
                return True
            def run(self, key):
                executed.append(key)
                return True, f"ran {key}"

        orig_eng = doctor_core.RepairEngine
        orig_collect = doctor_core.collect
        orig_state = dict(server.STATE)
        orig_write_audit = server.write_audit
        try:
            doctor_core.RepairEngine = FakeEngine
            doctor_core.collect = lambda *a, **kw: collect_called.append(True)
            server.write_audit = lambda *a, **kw: None
            server.STATE.update({"client": object(), "diag": FakeDiag(), "host": "192.168.2.143"})
            res = server.job_repair(["reboot", "phone_time_sync"])
            self.assertEqual(executed, ["phone_time_sync", "reboot"])
            self.assertEqual(collect_called, [])
            self.assertEqual([r["key"] for r in res["repairs"]], ["phone_time_sync", "reboot"])
        finally:
            doctor_core.RepairEngine = orig_eng
            doctor_core.collect = orig_collect
            server.write_audit = orig_write_audit
            server.STATE.clear()
            server.STATE.update(orig_state)


if __name__ == "__main__":
    unittest.main(verbosity=2)
