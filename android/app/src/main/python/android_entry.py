"""APK entry (v2.7): start the phone-edition HTTP server with v2.7 extensions."""
import json
import os
import threading
import traceback
import urllib.request

import server

_server = None


def _already_running():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/api/ping", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("app") == "orbbeccap-doctor"
    except Exception:
        return False


def start():
    global _server
    if _server is not None:
        return
    try:
        from java import jclass
        paths = jclass("com.orbbeccap.doctor.AppPaths")
        server.WEB_DIR = paths.webDir()
        log_dir = os.path.join(os.path.dirname(server.WEB_DIR), "logs")
        try:
            os.makedirs(log_dir, exist_ok=True)
            server.AUDIT_DIR = log_dir
            server.AUDIT_LOG = os.path.join(log_dir, "audit.log")
        except Exception:
            pass
        from javassh import JavaSSH
        server.connect_device = JavaSSH.connect

        try:
            import doctor_v27
            doctor_v27.install()
        except Exception:
            try:
                err_path = os.path.join(os.path.dirname(server.WEB_DIR), "v27_hook_error.log")
                with open(err_path, "w", encoding="utf-8") as fh:
                    fh.write(traceback.format_exc())
            except Exception:
                pass

        try:
            srv = server.ThreadingHTTPServer(("127.0.0.1", 8765), server.Handler)
        except OSError as exc:
            if getattr(exc, "errno", None) == 98 and _already_running():
                return
            raise
        srv.daemon_threads = True
        _server = srv
        threading.Thread(target=srv.serve_forever, name="doctor-http", daemon=True).start()
    except Exception:
        try:
            path = os.path.join(os.path.dirname(server.WEB_DIR), "boot_error.log")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(traceback.format_exc())
        except Exception:
            pass
        raise
