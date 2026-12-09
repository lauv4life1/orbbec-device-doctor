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
    private android.widget.LinearLayout cameraOverlay;
    private WebView cameraWeb;
    private TextView cameraTitle;
    private TextView cameraStatus;
    private android.widget.Button cameraFullscreenBtn;
    private boolean cameraFullscreen = false;
    private String currentCameraUrl = "";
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
        setupCameraOverlay(root);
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
        public void openCameraPreview(final String url, final String title) {
            ui.post(() -> showCameraPreview(url, title));
        }

        @JavascriptInterface
        public void closeCameraPreview() {
            ui.post(MainActivity.this::closeCameraPreview);
        }

        @JavascriptInterface
        public void openExternalUrl(final String url) {
            ui.post(() -> openInExternalBrowser(url));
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

    private int dp(int v) {
        return Math.round(android.util.TypedValue.applyDimension(
                android.util.TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }

    private android.widget.Button makeCamBtn(String label, int bgColor, int fgColor) {
        android.widget.Button btn = new android.widget.Button(this);
        btn.setText(label);
        btn.setAllCaps(false);
        btn.setTextColor(fgColor);
        btn.setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 12);
        btn.setMinimumHeight(0);
        btn.setMinHeight(0);
        btn.setMinimumWidth(0);
        btn.setMinWidth(0);
        btn.setPadding(dp(10), dp(6), dp(10), dp(6));
        android.graphics.drawable.GradientDrawable gd = new android.graphics.drawable.GradientDrawable();
        gd.setColor(bgColor);
        gd.setCornerRadius(dp(8));
        gd.setStroke(dp(1), android.graphics.Color.parseColor("#244432"));
        btn.setBackground(gd);
        android.widget.LinearLayout.LayoutParams lp = new android.widget.LinearLayout.LayoutParams(-2, -2);
        lp.setMarginStart(dp(6));
        btn.setLayoutParams(lp);
        return btn;
    }

    private boolean isLocalOrPrivateHost(String url) {
        try {
            java.net.URI u = new java.net.URI(url);
            String host = u.getHost();
            if (host == null || host.isEmpty()) return false;
            String low = host.toLowerCase(java.util.Locale.ROOT);
            if ("localhost".equals(low) || low.endsWith(".local")) return true;
            java.net.InetAddress addr = java.net.InetAddress.getByName(host);
            return addr.isLoopbackAddress() || addr.isSiteLocalAddress() || addr.isLinkLocalAddress();
        } catch (Throwable ignored) {
            return false;
        }
    }

    private void setupCameraOverlay(FrameLayout root) {
        cameraOverlay = new android.widget.LinearLayout(this);
        cameraOverlay.setOrientation(android.widget.LinearLayout.VERTICAL);
        cameraOverlay.setBackgroundColor(android.graphics.Color.parseColor("#050b08"));
        cameraOverlay.setVisibility(android.view.View.GONE);
        cameraOverlay.setClickable(true);
        cameraOverlay.setFocusable(true);

        android.widget.LinearLayout toolbar = new android.widget.LinearLayout(this);
        toolbar.setOrientation(android.widget.LinearLayout.HORIZONTAL);
        toolbar.setGravity(Gravity.CENTER_VERTICAL);
        toolbar.setBackgroundColor(android.graphics.Color.parseColor("#0b1610"));
        toolbar.setPadding(dp(8), dp(8), dp(8), dp(8));

        android.widget.Button backBtn = makeCamBtn("← 返回", android.graphics.Color.parseColor("#112319"), android.graphics.Color.parseColor("#e8f5ee"));
        ((android.widget.LinearLayout.LayoutParams) backBtn.getLayoutParams()).setMarginStart(0);
        backBtn.setOnClickListener(v -> closeCameraPreview());

        cameraTitle = new TextView(this);
        cameraTitle.setText("实时镜头预览");
        cameraTitle.setTextColor(android.graphics.Color.parseColor("#e8f5ee"));
        cameraTitle.setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 14);
        cameraTitle.setSingleLine(true);
        cameraTitle.setEllipsize(android.text.TextUtils.TruncateAt.END);
        cameraTitle.setPadding(dp(8), 0, dp(6), 0);
        android.widget.LinearLayout.LayoutParams titleLp = new android.widget.LinearLayout.LayoutParams(0, -2, 1f);
        cameraTitle.setLayoutParams(titleLp);

        android.widget.Button reloadBtn = makeCamBtn("刷新", android.graphics.Color.parseColor("#112319"), android.graphics.Color.parseColor("#00e676"));
        reloadBtn.setOnClickListener(v -> {
            if (cameraWeb != null && !currentCameraUrl.isEmpty()) {
                if (cameraStatus != null) {
                    cameraStatus.setText("正在重新加载实时镜头画面...");
                    cameraStatus.setVisibility(android.view.View.VISIBLE);
                }
                cameraWeb.loadUrl(currentCameraUrl);
            }
        });

        cameraFullscreenBtn = makeCamBtn("全屏", android.graphics.Color.parseColor("#112319"), android.graphics.Color.parseColor("#e8f5ee"));
        cameraFullscreenBtn.setOnClickListener(v -> toggleCameraFullscreen());

        android.widget.Button extBtn = makeCamBtn("浏览器", android.graphics.Color.parseColor("#112319"), android.graphics.Color.parseColor("#a4bcae"));
        extBtn.setOnClickListener(v -> openInExternalBrowser(currentCameraUrl));

        toolbar.addView(backBtn);
        toolbar.addView(cameraTitle);
        toolbar.addView(reloadBtn);
        toolbar.addView(cameraFullscreenBtn);
        toolbar.addView(extBtn);

        FrameLayout content = new FrameLayout(this);
        content.setBackgroundColor(android.graphics.Color.parseColor("#040906"));
        android.widget.LinearLayout.LayoutParams contentLp = new android.widget.LinearLayout.LayoutParams(-1, 0, 1f);
        content.setLayoutParams(contentLp);

        cameraWeb = new WebView(this);
        android.webkit.WebSettings cs = cameraWeb.getSettings();
        cs.setJavaScriptEnabled(true);
        cs.setDomStorageEnabled(true);
        cs.setLoadWithOverviewMode(true);
        cs.setUseWideViewPort(true);
        cs.setBuiltInZoomControls(true);
        cs.setDisplayZoomControls(false);
        cs.setMediaPlaybackRequiresUserGesture(false);
        cs.setMixedContentMode(android.webkit.WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);

        cameraWeb.setWebViewClient(new android.webkit.WebViewClient() {
            @Override
            public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
                if (cameraStatus != null) {
                    cameraStatus.setText("正在加载头戴实时镜头画面...\n" + url);
                    cameraStatus.setVisibility(android.view.View.VISIBLE);
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (cameraStatus != null && !"about:blank".equals(url)) {
                    cameraStatus.setVisibility(android.view.View.GONE);
                }
            }

            @Override
            public void onReceivedError(WebView view, android.webkit.WebResourceRequest request, android.webkit.WebResourceError error) {
                if (request != null && !request.isForMainFrame()) return;
                String desc = error != null && error.getDescription() != null ? error.getDescription().toString() : "连接失败";
                view.loadUrl("about:blank");
                if (cameraStatus != null) {
                    cameraStatus.setText("无法加载镜头页面（" + desc + "）\n\n请确认设备已开机且与手机处于同一 Wi-Fi，或已连接头戴热点（192.168.50.1），并检查镜头预览服务是否启动。也可点击右上角「浏览器」兜底打开。");
                    cameraStatus.setVisibility(android.view.View.VISIBLE);
                }
            }

            @Override
            public void onReceivedSslError(WebView view, android.webkit.SslErrorHandler handler, android.net.http.SslError error) {
                String errUrl = error != null ? error.getUrl() : currentCameraUrl;
                if (isLocalOrPrivateHost(errUrl)) {
                    handler.proceed();
                } else {
                    handler.cancel();
                }
            }
        });

        cameraWeb.setWebChromeClient(new android.webkit.WebChromeClient() {
            @Override
            public void onPermissionRequest(final android.webkit.PermissionRequest request) {
                ui.post(() -> {
                    try {
                        request.grant(request.getResources());
                    } catch (Throwable ignored) {}
                });
            }
        });

        cameraStatus = new TextView(this);
        cameraStatus.setTextColor(android.graphics.Color.parseColor("#c8ebd7"));
        cameraStatus.setBackgroundColor(android.graphics.Color.parseColor("#EE050B08"));
        cameraStatus.setGravity(Gravity.CENTER);
        cameraStatus.setPadding(dp(24), dp(24), dp(24), dp(24));
        cameraStatus.setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 14);
        cameraStatus.setVisibility(android.view.View.GONE);

        content.addView(cameraWeb, new FrameLayout.LayoutParams(-1, -1));
        content.addView(cameraStatus, new FrameLayout.LayoutParams(-1, -1));

        cameraOverlay.addView(toolbar, new android.widget.LinearLayout.LayoutParams(-1, -2));
        cameraOverlay.addView(content);
        root.addView(cameraOverlay, new FrameLayout.LayoutParams(-1, -1));
    }

    private void showCameraPreview(String url, String title) {
        if (url == null || url.trim().isEmpty()) return;
        String cleanUrl = url.trim();
        String lower = cleanUrl.toLowerCase(java.util.Locale.ROOT);
        if (!lower.startsWith("http://") && !lower.startsWith("https://")) {
            openInExternalBrowser(cleanUrl);
            return;
        }
        currentCameraUrl = cleanUrl;
        if (cameraTitle != null) {
            cameraTitle.setText(title != null && !title.trim().isEmpty() ? title.trim() : "实时镜头预览");
        }
        if (cameraStatus != null) {
            cameraStatus.setText("正在连接头戴镜头服务...\n" + cleanUrl);
            cameraStatus.setVisibility(android.view.View.VISIBLE);
        }
        if (cameraOverlay != null) {
            cameraOverlay.setVisibility(android.view.View.VISIBLE);
            cameraOverlay.bringToFront();
        }
        if (cameraWeb != null) {
            cameraWeb.setKeepScreenOn(true);
            cameraWeb.loadUrl(cleanUrl);
        }
    }

    private void closeCameraPreview() {
        setImmersiveSystemUi(false);
        cameraFullscreen = false;
        if (cameraFullscreenBtn != null) cameraFullscreenBtn.setText("全屏");
        if (cameraWeb != null) {
            cameraWeb.stopLoading();
            cameraWeb.loadUrl("about:blank");
            cameraWeb.setKeepScreenOn(false);
        }
        if (cameraOverlay != null) {
            cameraOverlay.setVisibility(android.view.View.GONE);
        }
    }

    private void toggleCameraFullscreen() {
        cameraFullscreen = !cameraFullscreen;
        setImmersiveSystemUi(cameraFullscreen);
        if (cameraFullscreenBtn != null) {
            cameraFullscreenBtn.setText(cameraFullscreen ? "退出全屏" : "全屏");
        }
    }

    private void setImmersiveSystemUi(boolean enable) {
        try {
            android.view.View decor = getWindow().getDecorView();
            if (enable) {
                decor.setSystemUiVisibility(
                        android.view.View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | android.view.View.SYSTEM_UI_FLAG_FULLSCREEN
                        | android.view.View.SYSTEM_UI_FLAG_HIDE_NAVIGATION);
            } else {
                decor.setSystemUiVisibility(android.view.View.SYSTEM_UI_FLAG_VISIBLE);
            }
        } catch (Throwable ignored) {}
    }

    private void openInExternalBrowser(String url) {
        if (url == null || url.trim().isEmpty()) return;
        String target = url.trim();
        try {
            android.net.Uri u = android.net.Uri.parse(target);
            if (target.contains("/cam_player.html")) {
                String raw = u.getQueryParameter("raw");
                if (raw != null && !raw.trim().isEmpty()) target = raw.trim();
            }
            android.content.Intent i = new android.content.Intent(
                    android.content.Intent.ACTION_VIEW, android.net.Uri.parse(target));
            startActivity(i);
        } catch (Throwable t) {
            android.widget.Toast.makeText(this, "未找到可打开该地址的应用：" + target, android.widget.Toast.LENGTH_SHORT).show();
        }
    }

    @Override
    public void onBackPressed() {
        if (cameraOverlay != null && cameraOverlay.getVisibility() == android.view.View.VISIBLE) {
            closeCameraPreview();
            return;
        }
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
