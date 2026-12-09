package com.orbbeccap.doctor;

import android.content.Context;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;

/** 把 APK 内置的双目 / 六目 / YOLO 升级资源复制到应用私有目录，供升级引擎直接使用。 */
public final class AssetExport {
    private static final String ASSET = "upgrade_pkg";
    private static final String REVISION = "7";
    private static Context sCtx;

    private AssetExport() {}

    public static void init(Context ctx) {
        sCtx = ctx.getApplicationContext();
    }

    public static String bundledVersion() {
        return bundledVersionFor(ASSET);
    }

    public static String bundledVersionFor(String assetDir) {
        return bundledFileFor(assetDir, "VERSION");
    }

    public static String bundledFileFor(String assetDir, String fileName) {
        if (sCtx == null || assetDir == null || assetDir.trim().isEmpty()
                || fileName == null || fileName.trim().isEmpty()) return "";
        try (InputStream in = sCtx.getAssets().open(assetDir.trim() + "/" + fileName.trim())) {
            byte[] buf = new byte[128];
            int n = in.read(buf);
            if (n <= 0) return "";
            return new String(buf, 0, n, "UTF-8").trim();
        } catch (Exception e) {
            return "";
        }
    }

    public static synchronized String exportBundled() {
        return exportBundledFor(ASSET, "bundled");
    }

    public static synchronized String exportBundledFor(String assetDir, String prefix) {
        if (sCtx == null || assetDir == null || assetDir.trim().isEmpty()) return "";
        String cleanAsset = assetDir.trim();
        String cleanPrefix = (prefix == null || prefix.trim().isEmpty()) ? "bundled" : prefix.trim();
        String ver = bundledVersionFor(cleanAsset);
        if (ver.isEmpty()) return "";
        File upgradeDir = new File(sCtx.getFilesDir(), "upgrade");
        File dest = new File(upgradeDir, cleanPrefix + "-" + ver + "-r" + REVISION);
        File marker = new File(dest, ".ready");
        if (marker.isFile()) return dest.getAbsolutePath();
        try {
            File[] old = upgradeDir.listFiles();
            if (old != null) {
                String match = cleanPrefix + "-";
                for (File f : old) {
                    if (f.getName().startsWith(match) && !f.equals(dest)) deleteRec(f);
                }
            }
            deleteRec(dest);
            copyRec(cleanAsset, dest);
            try (FileOutputStream out = new FileOutputStream(marker)) {
                out.write(ver.getBytes("UTF-8"));
            }
            return dest.getAbsolutePath();
        } catch (Exception e) {
            deleteRec(dest);
            return "";
        }
    }

    private static void copyRec(String assetPath, File dest) throws Exception {
        String[] list = sCtx.getAssets().list(assetPath);
        if (list == null || list.length == 0) {
            File parent = dest.getParentFile();
            if (parent != null) parent.mkdirs();
            try (InputStream in = sCtx.getAssets().open(assetPath);
                 FileOutputStream out = new FileOutputStream(dest)) {
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            }
            return;
        }
        dest.mkdirs();
        for (String name : list) {
            // AAPT 会解压并改名 .gz 资源；用 .gz.bin 存包，释放时还原真实文件名。
            String outName = name.endsWith(".gz.bin") ? name.substring(0, name.length() - 4) : name;
            copyRec(assetPath + "/" + name, new File(dest, outName));
        }
    }

    private static void deleteRec(File f) {
        if (f == null || !f.exists()) return;
        File[] kids = f.listFiles();
        if (kids != null) for (File k : kids) deleteRec(k);
        f.delete();
    }
}
