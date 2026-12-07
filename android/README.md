# Android 主交付工程（v1.7）

包名 `com.orbbeccap.doctor`，`versionCode 8 / versionName 1.7`，minSdk 29 / targetSdk 34。

技术栈：Android WebView + Chaquopy(Python 3.13) + 本地 HTTP 服务(127.0.0.1:8765) + JSch(SSH)。

## 目录

```
android/
├── build.gradle / settings.gradle / gradle.properties
└── app/
    ├── build.gradle                    versionCode / versionName / Chaquopy 配置
    └── src/main/
        ├── AndroidManifest.xml
        ├── java/com/orbbeccap/doctor/
        │   ├── MainActivity.java       WebView + Bridge + 启动本地服务
        │   ├── SshBridge.java          JSch 通道（exec，返回 base64）
        │   ├── AssetExport.java        内置升级包释放
        │   ├── NetInfo.java            网段信息（扫描用）
        │   └── AppPaths.java           路径常量
        ├── python/
        │   ├── server.py               HTTP 路由：connect/scan/state/report/inventory/upgrade
        │   ├── doctor_core.py          采集(collect) / 诊断(diagnose) / 修复(RepairEngine) / 报告(render_html)
        │   ├── upgrade.py              预检 / 准备内置包 / 执行部署 / 状态机
        │   ├── device_versions.py      设备版本目录
        │   ├── javassh.py              Python 侧的 JSch 桥
        │   └── android_entry.py        启动入口，覆写 server.connect_device
        ├── assets/web/                 前端页面（index.html / app.js / app.css / demo*.json）
        └── res/drawable/ic_launcher.xml
```

## ⚠️ 内置升级包不在本仓库

`app/src/main/assets/upgrade_pkg/`（当前约 11 MB，版本 **0.4.19**）属于供应商固件发布包，含 `orbbeccap-0.4.19-armhf.tar.gz.bin`、`hand_bigin2.img`、设备脚本与 `ssh-release.pub` 证书，**不入公开仓库**，已在 `.gitignore` 中忽略。

要从零编译，需先把供应商 0.4.19 包解出的内容放回该路径，至少包含：

```
app/src/main/assets/upgrade_pkg/
├── Releases/orbbeccap-0.4.19-armhf.tar.gz.bin
├── Releases/hand_bigin2.img
├── Releases/RELEASE_NOTES_0.4.19.md
├── scripts/host/deploy_launcher.py
└── scripts/config/ssh-release.pub
```

`upgrade.py` 在 `prepare_bundled` 时会做必需文件校验，缺文件会直接报错。

## 构建

依赖：JDK 17、Android SDK 34、Gradle 8.7（工程未带 wrapper）。

```bash
cd android
export JAVA_HOME=<jdk17>
export ANDROID_HOME=<android-sdk>
export GRADLE_USER_HOME=<gradle-home>
gradle --no-daemon assembleRelease
```

产物：`app/build/outputs/apk/release/app-release.apk`（约 53 MB）。

本机原始构建环境：Gradle 在 `C:/tmp/apkbuild/gradle-8.7`，SDK 在 `C:/tmp/apkbuild/sdk`。换机需重搭，见仓库 `docs/版本盘点_20261204.md` §3。

## 另一条构建路径：`tools/build_apk.py`（0.4.19 就是这样出的）

不重编 Gradle，直接拿一个已签名 APK 当底座，替换 `assets/upgrade_pkg/` 与 Python / web 资源，再用原签名重签 —— 好处是**保住应用签名可覆盖安装**，代价是 versionCode/versionName 不变（0.4.19 包的 manifest 仍是 code 8 / v1.7）。

```bash
python tools/build_apk.py <原APK> <输出APK> [--polished]
```

`--polished` 时使用当前 `app/src/main/` 下的 python 与 web 资源（即本仓库源码），否则只换固件、沿用原 APK 内的应用代码。

## 与其它形态的关系

| 形态 | 目录 | 状态 |
| --- | --- | --- |
| Android APK | `android/`（本目录） | **主交付**，v1.7 |
| 桌面 Tkinter 版 | `源码/` | 停在 v1.0，无升级功能，仅历史留存 |
| 局域网 Web 版 | `手机版/设备医生-手机版/` | 与 APK 同源 `doctor_core.py`，可独立跑 |
| 早期只读单文件版 | `旧版-只读体检/` | 仅体检，无修复 |
