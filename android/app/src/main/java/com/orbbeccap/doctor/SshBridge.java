package com.orbbeccap.doctor;

import android.util.Base64;

import com.jcraft.jsch.ChannelExec;
import com.jcraft.jsch.JSch;
import com.jcraft.jsch.Logger;
import com.jcraft.jsch.Session;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.util.HashMap;
import java.util.Map;
import java.util.Properties;

/**
 * SSH bridge called from Python through Chaquopy (javassh.py).
 * Returns JSON with base64-encoded stdout/stderr so Python keeps its own decoding.
 */
public class SshBridge {
    private static final Map<String, Session> CACHE = new HashMap<>();

    private static final Logger LOGGER = new Logger() {
        @Override
        public boolean isEnabled(int level) {
            return level <= Logger.INFO;
        }

        @Override
        public void log(int level, String message) {
            android.util.Log.d("OrbbecJSch", message);
        }
    };

    private static Session obtain(String host, String user, String password, int port) throws Exception {
        JSch.setLogger(LOGGER);
        String key = key(host, user, password, port);
        synchronized (CACHE) {
            Session s = CACHE.get(key);
            if (s != null && s.isConnected()) return s;
            JSch jsch = new JSch();
            s = jsch.getSession(user, host, port);
            s.setPassword(password);
            Properties cfg = new Properties();
            cfg.put("StrictHostKeyChecking", "no");
            cfg.put("PreferredAuthentications", "password,keyboard-interactive");
            s.setConfig(cfg);
            s.setServerAliveInterval(15000);
            s.setTimeout(30000);
            s.connect(12000);
            CACHE.put(key, s);
            return s;
        }
    }

    private static String key(String host, String user, String password, int port) {
        return user + "@" + host + ":" + port + ":" + (password == null ? "" : password.hashCode());
    }

    private static void drop(String key) {
        Session s;
        synchronized (CACHE) {
            s = CACHE.remove(key);
        }
        if (s != null) {
            try { s.disconnect(); } catch (Exception ignored) { }
        }
    }

    public static String exec(String host, String user, String password, int port, String cmd, int timeoutSec) {
        JSONObject r = new JSONObject();
        String key = key(host, user, password, port);
        int t = Math.max(5, timeoutSec);
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        ByteArrayOutputStream err = new ByteArrayOutputStream();
        try {
            Session session = obtain(host, user, password, port);
            ChannelExec ch = (ChannelExec) session.openChannel("exec");
            try {
                ch.setCommand(cmd);
                ch.setErrStream(err, true);
                InputStream in = ch.getInputStream();
                ch.connect(10000);
                byte[] buf = new byte[8192];
                long deadline = System.currentTimeMillis() + t * 1000L;
                boolean timedOut = false;
                while (true) {
                    int n;
                    while (in.available() > 0 && (n = in.read(buf)) > 0) out.write(buf, 0, n);
                    if (ch.isClosed()) {
                        while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                        break;
                    }
                    if (System.currentTimeMillis() > deadline) {
                        timedOut = true;
                        break;
                    }
                    Thread.sleep(15);
                }
                if (timedOut) safePut(r, "error", "SSH 命令超时（" + t + "s）");
                safePut(r, "code", ch.getExitStatus());
            } finally {
                ch.disconnect();
            }
        } catch (Exception e) {
            drop(key);
            safePut(r, "error", friendly(e));
        }
        safePut(r, "out", Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP));
        safePut(r, "err", Base64.encodeToString(err.toByteArray(), Base64.NO_WRAP));
        return r.toString();
    }

    private static void safePut(JSONObject obj, String key, Object value) {
        try {
            obj.put(key, value);
        } catch (Exception ignored) {
        }
    }

    private static String friendly(Exception e) {
        String msg = e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage();
        String low = msg.toLowerCase();
        if (low.contains("auth fail") || low.contains("auth cancel")) {
            return "SSH 认证失败（密码或用户不对）";
        }
        if (low.contains("timeout") || low.contains("timed out")) {
            return "连接超时：设备不可达或不在同一网络";
        }
        if (low.contains("connection refused")) {
            return "SSH 端口未开放";
        }
        if (low.contains("no route to host") || low.contains("network is unreachable")) {
            return "网络不可达：确认手机已连设备 AP 或热点";
        }
        return "SSH 错误：" + msg;
    }
}
