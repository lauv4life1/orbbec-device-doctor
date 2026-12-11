package com.orbbeccap.doctor;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.provider.MediaStore;
import android.provider.Settings;
import android.webkit.PermissionRequest;
import android.webkit.WebView;
import android.widget.Toast;
import java.io.File;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import org.json.JSONObject;

public final class DoctorV27Native {
    private static final Handler UI = new Handler(Looper.getMainLooper());
    private static volatile Context appContext;
    private static long lastBackAtMs = 0L;

    public static void init(Context ctx) {
        if (ctx != null) {
            appContext = ctx.getApplicationContext();
        }
    }

    /**
     * 快捷跳转系统 Wi-Fi 设置页，方便现场人员切换头戴/腕部热点。
     */
    public static void openWifiSettings(Activity activity) {
        if (activity == null) return;
        UI.post(() -> {
            try {
                Intent intent = new Intent(Settings.ACTION_WIFI_SETTINGS);
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                activity.startActivity(intent);
            } catch (Throwable err) {
                Toast.makeText(activity, "无法打开系统 Wi-Fi 设置，请手动下拉状态栏切换", Toast.LENGTH_SHORT).show();
            }
        });
    }

    /**
     * 原生剪贴板复制（规避 Android WebView HTTP 环境下 navigator.clipboard 不可用的问题）。
     */
    public static void copyText(Activity activity, String text) {
        if (activity == null || text == null) return;
        UI.post(() -> {
            try {
                ClipboardManager cm = (ClipboardManager) activity.getSystemService(Context.CLIPBOARD_SERVICE);
                if (cm != null) {
                    cm.setPrimaryClip(ClipData.newPlainText("cyberorigin", text));
                }
            } catch (Throwable ignored) {
            }
        });
    }

    /**
     * #24 供 Python 后台（/api/camera/snapshot）调用，将 PNG 抓拍直接写入系统“下载”目录。
     * 返回空字符串表示成功，非空为错误原因。
     */
    public static String savePngFromPython(String filename, byte[] pngBytes) {
        Context ctx = appContext;
        if (ctx == null || pngBytes == null || pngBytes.length == 0) {
            return "未初始化或数据为空";
        }
        String safeName = (filename == null || filename.trim().isEmpty()) ? "cam_snapshot.png" : filename.trim();
        safeName = safeName.replaceAll("[\\\\/:*?\"<>|]", "_");
        if (!safeName.toLowerCase().endsWith(".png")) {
            safeName = safeName + ".png";
        }
        Uri uri = null;
        try {
            ContentResolver cr = ctx.getContentResolver();
            ContentValues cv = new ContentValues();
            cv.put(MediaStore.Downloads.DISPLAY_NAME, safeName);
            cv.put(MediaStore.Downloads.MIME_TYPE, "image/png");
            cv.put(MediaStore.Downloads.IS_PENDING, 1);
            uri = cr.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv);
            if (uri == null) return "无法创建下载文件";
            try (OutputStream os = cr.openOutputStream(uri)) {
                if (os == null) return "无法写入下载文件";
                os.write(pngBytes);
                os.flush();
            }
            ContentValues doneCv = new ContentValues();
            doneCv.put(MediaStore.Downloads.IS_PENDING, 0);
            cr.update(uri, doneCv, null, null);
            return "";
        } catch (Throwable err) {
            if (uri != null) {
                try {
                    ctx.getContentResolver().delete(uri, null, null);
                } catch (Throwable ignored) {
                }
            }
            return err.getMessage() != null ? err.getMessage() : err.toString();
        }
    }

    /**
     * #18 系统返回键拦截：优先交给前端关闭弹层 / 拦截升级中误退，其次双击返回退出。
     */
    public static void handleBackPressed(Activity activity, WebView web) {
        if (activity == null) return;
        if (web == null) {
            activity.finish();
            return;
        }
        try {
            web.evaluateJavascript(
                "(function(){return window.onDoctorBackPress?window.onDoctorBackPress():'exit_confirm';})()",
                result -> {
                    if (result != null && result.contains("handled")) {
                        return;
                    }
                    long now = System.currentTimeMillis();
                    if (now - lastBackAtMs <= 2000L) {
                        lastBackAtMs = 0L;
                        activity.finish();
                    } else {
                        lastBackAtMs = now;
                        Toast.makeText(activity, "再按一次返回键退出设备医生", Toast.LENGTH_SHORT).show();
                    }
                }
            );
        } catch (Throwable ignored) {
            activity.finish();
        }
    }

    /**
     * #19 清理历史上手动导入的旧安装包缓存（仅保留最新 1 份，防止持续占满手机存储）。
     */
    public static void cleanupOldImports(File dir, String keepName) {
        if (dir == null || !dir.isDirectory()) return;
        try {
            File[] files = dir.listFiles();
            if (files == null) return;
            for (File f : files) {
                if (f == null || !f.isFile()) continue;
                String n = f.getName();
                if (n.equals(keepName)) continue;
                String low = n.toLowerCase();
                if (low.endsWith(".zip") || low.endsWith(".tar.gz") || low.endsWith(".tgz")
                        || low.endsWith(".rknn") || low.endsWith(".bin")) {
                    // 仅清理导入到根目录下的旧临时包，不碰子目录
                    //noinspection ResultOfMethodCallIgnored
                    f.delete();
                }
            }
        } catch (Throwable ignored) {
        }
    }

    /**
     * #20 原子写入报告到 MediaStore Downloads（带 IS_PENDING），回调 JS 真实结果，并支持一键系统分享。
     */
    public static void saveOrShareHtml(Activity activity, WebView web, String filename, String html, boolean shareAfter) {
        if (activity == null) return;
        String safeName = (filename == null || filename.trim().isEmpty()) ? "报告.html" : filename.trim();
        safeName = safeName.replaceAll("[\\\\/:*?\"<>|]", "_");
        if (!safeName.toLowerCase().endsWith(".html")) {
            safeName = safeName + ".html";
        }
        final String finalName = safeName;
        final String content = html == null ? "" : html;

        Uri uri = null;
        try {
            ContentResolver cr = activity.getContentResolver();
            ContentValues cv = new ContentValues();
            cv.put(MediaStore.Downloads.DISPLAY_NAME, finalName);
            cv.put(MediaStore.Downloads.MIME_TYPE, "text/html");
            cv.put(MediaStore.Downloads.IS_PENDING, 1);
            uri = cr.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv);
            if (uri == null) {
                throw new RuntimeException("无法创建下载文件");
            }
            try (OutputStream os = cr.openOutputStream(uri)) {
                if (os == null) throw new RuntimeException("无法写入下载文件");
                os.write(content.getBytes(StandardCharsets.UTF_8));
                os.flush();
            }
            ContentValues doneCv = new ContentValues();
            doneCv.put(MediaStore.Downloads.IS_PENDING, 0);
            cr.update(uri, doneCv, null, null);

            final Uri finalUri = uri;
            notifyJsSave(activity, web, true, shareAfter ? "正在调起系统分享…" : ("报告已保存到“下载”：" + finalName));
            if (shareAfter) {
                UI.post(() -> {
                    try {
                        Intent send = new Intent(Intent.ACTION_SEND);
                        send.setType("text/html");
                        send.putExtra(Intent.EXTRA_STREAM, finalUri);
                        send.putExtra(Intent.EXTRA_SUBJECT, finalName);
                        send.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                        Intent chooser = Intent.createChooser(send, "分享运维报告");
                        chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                        activity.startActivity(chooser);
                    } catch (Throwable err) {
                        Toast.makeText(activity, "调起分享失败：" + err.getMessage(), Toast.LENGTH_LONG).show();
                    }
                });
            }
        } catch (Throwable err) {
            if (uri != null) {
                try {
                    activity.getContentResolver().delete(uri, null, null);
                } catch (Throwable ignored) {
                }
            }
            String msg = err.getMessage() != null ? err.getMessage() : err.toString();
            notifyJsSave(activity, web, false, "保存失败：" + msg);
        }
    }

    private static void notifyJsSave(Activity activity, WebView web, boolean ok, String msg) {
        UI.post(() -> {
            if (web != null) {
                try {
                    String js = "window.onDoctorSaveResult&&window.onDoctorSaveResult("
                        + (ok ? "true" : "false") + "," + JSONObject.quote(msg) + ");";
                    web.evaluateJavascript(js, null);
                    return;
                } catch (Throwable ignored) {
                }
            }
            Toast.makeText(activity, msg, ok ? Toast.LENGTH_SHORT : Toast.LENGTH_LONG).show();
        });
    }

    /**
     * #25 WebView 权限请求来源校验：仅放行本机或私网设备来源，拦截未知外网页面。
     */
    public static void handlePermissionRequest(PermissionRequest req) {
        if (req == null) return;
        try {
            Uri origin = req.getOrigin();
            if (isAllowedOrigin(origin)) {
                req.grant(req.getResources());
            } else {
                req.deny();
            }
        } catch (Throwable ignored) {
            try {
                req.deny();
            } catch (Throwable ignored2) {
            }
        }
    }

    private static boolean isAllowedOrigin(Uri origin) {
        if (origin == null) return false;
        String host = origin.getHost();
        if (host == null || host.isEmpty()) return false;
        String low = host.toLowerCase();
        // 纯字符串/数值校验，严禁在 UI 线程触发 InetAddress.getByName DNS 解析（避免 NetworkOnMainThreadException）
        if ("localhost".equals(low) || "127.0.0.1".equals(low) || "::1".equals(low)) return true;
        if (low.endsWith(".local") && !"localhost.local".equals(low)) return true;
        return isPrivateIpv4Literal(low);
    }

    private static boolean isPrivateIpv4Literal(String host) {
        String[] parts = host.split("\\.");
        if (parts.length != 4) return false;
        int[] o = new int[4];
        for (int i = 0; i < 4; i++) {
            if (parts[i].isEmpty() || parts[i].length() > 3) return false;
            try {
                int v = Integer.parseInt(parts[i]);
                if (v < 0 || v > 255) return false;
                o[i] = v;
            } catch (NumberFormatException e) {
                return false;
            }
        }
        if (o[0] == 10) return true;
        if (o[0] == 172 && o[1] >= 16 && o[1] <= 31) return true;
        if (o[0] == 192 && o[1] == 168) return true;
        if (o[0] == 169 && o[1] == 254) return true;
        return false;
    }
}
