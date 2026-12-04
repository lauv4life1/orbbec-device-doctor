package com.orbbeccap.doctor;

public class AppPaths {
    private static volatile String webDir = "";

    public static void setWebDir(String path) {
        webDir = path == null ? "" : path;
    }

    public static String webDir() {
        return webDir;
    }
}
