package com.orbbeccap.doctor;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.database.Cursor;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.view.Gravity;
import android.view.View;
import android.webkit.JavascriptInterface;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;

public class MainActivity extends Activity {
    private static final Object BOOT_LOCK = new Object();
    private static boolean sBooted = false;
    private static final int REQ_PICK_ZIP = 41;
    private static final int REQ_PICK_PKG = 42;
    private volatile String pendingPickKind = "bino";

    private WebView web;
    private TextView status;
    private final Handler ui = new Handler(Looper.getMainLooper());

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        AssetExport.init(this);
        getWindow().setStatusBarColor(Color.parseColor("#050b08"));
        getWindow().setNavigationBarColor(Color.parseColor("#050b08"));

        FrameLayout root = new FrameLayout(this);
        root.setFitsSystemWindows(true);
        root.setBackgroundColor(Color.parseColor("#050b08"));

        web = new WebView(this);
        web.setBackgroundColor(Color.parseColor("#050b08"));
        web.setVisibility(View.INVISIBLE);

        status = new TextView(this);
        status.setTextColor(Color.parseColor("#7ddcb0"));
        status.setTextSize(14);
        status.setGravity(Gravity.CENTER);
        status.setPadding(40, 0, 40, 0);
        status.setText("正在启动 CyberOrigin 设备医生…\n首次启动约需几秒");
        status.setOnClickListener(v -> {
            if (status.getText().toString().startsWith("启动失败")) {
                status.setText("正在重试…");
                new Thread(this::boot, "doctor-boot").start();
            }
        });

        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        root.addView(status, new FrameLayout.LayoutParams(-1, -2, Gravity.CENTER));
        setContentView(root);

        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setAllowFileAccess(false);
        ws.setAllowContentAccess(false);
        ws.setCacheMode(WebSettings.LOAD_NO_CACHE);
        if ((getApplicationInfo().flags & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0) {
            WebView.setWebContentsDebuggingEnabled(true);
        }

        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                status.setVisibility(View.GONE);
                web.setVisibility(View.VISIBLE);
            }

            @Override
            public void onReceivedError(WebView view, int code, String desc, String failingUrl) {
                status.setText("界面加载失败：" + desc + "\n请退出重试，或截图反馈给研发");
            }
        });
        web.addJavascriptInterface(new Bridge(), "AndroidDoctor");

        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(this));
        }
        new Thread(this::boot, "doctor-boot").start();
    }

    private void boot() {
        try {
            synchronized (BOOT_LOCK) {
                if (!sBooted) {
                    File webDir = new File(getFilesDir(), "web");
                    copyRec("web", webDir);
                    AppPaths.setWebDir(webDir.getAbsolutePath());
                    Python.getInstance().getModule("android_entry").callAttr("start");
                    sBooted = true;
                }
            }
            if (!waitPort("127.0.0.1", 8765, 20000)) {
                throw new RuntimeException("本地服务启动超时");
            }
            String url = "http://127.0.0.1:8765/";
            if (getIntent().getBooleanExtra("demo", false)) {
                url += "?demo=1";
            }
            final String target = url;
            ui.post(() -> web.loadUrl(target));
        } catch (Throwable t) {
            String msg = t.getMessage() == null ? t.toString() : t.getMessage();
            ui.post(() -> status.setText("启动失败：" + msg + "\n点这里重试，或截图反馈给研发"));
        }
    }

    private void copyRec(String assetPath, File dest) throws Exception {
        String[] list = getAssets().list(assetPath);
        if (list == null || list.length == 0) {
            File parent = dest.getParentFile();
            if (parent != null) parent.mkdirs();
            try (InputStream in = getAssets().open(assetPath);
                 FileOutputStream out = new FileOutputStream(dest)) {
                byte[] buf = new byte[8192];
                int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            }
            return;
        }
        dest.mkdirs();
        for (String name : list) {
            copyRec(assetPath + "/" + name, new File(dest, name));
        }
    }

    private boolean waitPort(String host, int port, long timeoutMs) {
        long end = System.currentTimeMillis() + timeoutMs;
        while (System.currentTimeMillis() < end) {
            try (Socket s = new Socket()) {
                s.connect(new InetSocketAddress(host, port), 400);
                return true;
            } catch (Exception ignored) {
                try { Thread.sleep(120); } catch (InterruptedException e) { return false; }
            }
        }
        return false;
    }

    private class Bridge {
        @JavascriptInterface
        public void pickZip() {
            pickPackage("bino");
        }

        @JavascriptInterface
        public void pickPackage(final String kind) {
            pendingPickKind = (kind == null || kind.trim().isEmpty()) ? "bino" : kind.trim();
            ui.post(() -> {
                try {
                    Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT);
                    i.addCategory(Intent.CATEGORY_OPENABLE);
                    i.setType("*/*");
                    i.putExtra(Intent.EXTRA_MIME_TYPES,
                            new String[]{"application/zip", "application/gzip", "application/x-gzip", "application/octet-stream", "*/*"});
                    startActivityForResult(i, "bino".equals(pendingPickKind) ? REQ_PICK_ZIP : REQ_PICK_PKG);
                } catch (Exception e) {
                    toastOnUi("无法打开文件选择器：" + e.getMessage());
                }
            });
        }

        @JavascriptInterface
        public void keepAwake(final boolean on) {
            ui.post(() -> {
                if (web != null) web.setKeepScreenOn(on);
            });
        }

        @JavascriptInterface
        public void saveHtml(String name, String html) {
            try {
                String safe = (name == null || name.trim().isEmpty()) ? "报告.html" : name;
                safe = safe.replaceAll("[\\\\/:*?\"<>|]", "_");
                ContentValues v = new ContentValues();
                v.put(MediaStore.Downloads.DISPLAY_NAME, safe);
                v.put(MediaStore.Downloads.MIME_TYPE, "text/html");
                Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
                if (uri == null) throw new RuntimeException("无法创建下载文件");
                try (OutputStream os = getContentResolver().openOutputStream(uri)) {
                    if (os == null) throw new RuntimeException("无法写入下载文件");
                    os.write(html.getBytes(StandardCharsets.UTF_8));
                }
                ui.post(() -> Toast.makeText(MainActivity.this,
                        "报告已保存到“下载”", Toast.LENGTH_LONG).show());
            } catch (Exception e) {
                String msg = e.getMessage() == null ? e.toString() : e.getMessage();
                ui.post(() -> Toast.makeText(MainActivity.this,
                        "保存失败：" + msg, Toast.LENGTH_LONG).show());
            }
        }
    }

    private void toastOnUi(final String msg) {
        ui.post(() -> Toast.makeText(MainActivity.this, msg, Toast.LENGTH_LONG).show());
    }

    private String queryDisplayName(Uri uri) {
        try (Cursor c = getContentResolver().query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (c != null && c.moveToFirst()) {
                int idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (idx >= 0) {
                    String name = c.getString(idx);
                    if (name != null && !name.trim().isEmpty()) {
                        return name.replaceAll("[\\\\/:*?\"<>|]", "_");
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return "";
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if ((requestCode != REQ_PICK_ZIP && requestCode != REQ_PICK_PKG)
                || resultCode != RESULT_OK || data == null || data.getData() == null) {
            return;
        }
        final Uri uri = data.getData();
        final String kind = requestCode == REQ_PICK_ZIP ? "bino" : pendingPickKind;
        toastOnUi("正在导入安装包…");
        new Thread(() -> {
            try {
                File dir = getExternalFilesDir(null);
                if (dir == null) dir = getFilesDir();
                String originalName = queryDisplayName(uri);
                String fallbackName = "yolo".equals(kind) ? "model.rknn"
                        : ("six".equals(kind) ? "cyber-cap-package.tar.gz" : "upgrade-package.zip");
                File dest = new File(dir, originalName.isEmpty() ? fallbackName : originalName);
                try (InputStream in = getContentResolver().openInputStream(uri);
                     FileOutputStream out = new FileOutputStream(dest)) {
                    if (in == null) throw new RuntimeException("无法读取所选文件");
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                }
                final String path = dest.getAbsolutePath();
                ui.post(() -> {
                    if (requestCode == REQ_PICK_ZIP) {
                        web.evaluateJavascript(
                                "window.onDoctorZip&&window.onDoctorZip(" + JSONObject.quote(path) + ")", null);
                    } else {
                        web.evaluateJavascript(
                                "window.onDoctorPackage&&window.onDoctorPackage("
                                        + JSONObject.quote(path) + "," + JSONObject.quote(kind) + ")", null);
                    }
                });
            } catch (Exception e) {
                toastOnUi("导入失败：" + e.getMessage());
            }
        }, "doctor-zip").start();
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
