# Android 主交付工程（2.9）

包名 `com.orbbeccap.doctor`，`versionCode 19 / versionName 2.9`（Gradle 基线仍为 15 / 2.5，2.7 起由 `tools/v27/` 增量打包改号），minSdk 29 / targetSdk 34。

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
        │   ├── MainActivity.java       WebView + Bridge + 启动本地服务 + 本地选包
        │   ├── SshBridge.java          JSch 通道（exec，返回 base64）
        │   ├── AssetExport.java        多套内置升级包释放（upgrade_pkg / upgrade_pkg_six / yolo_pkg）
        │   ├── NetInfo.java            网段信息（扫描用）
        │   └── AppPaths.java           路径常量
        ├── python/
        │   ├── server.py               HTTP 路由：connect/scan/state/report/inventory/upgrade
        │   ├── doctor_core.py          采集(collect) / 诊断(diagnose) / 修复(RepairEngine) / 报告(render_html)
        │   ├── upgrade.py              预检 / 准备内置包 / 执行部署 / 状态机（双目 + 六目 + YOLO）
        │   ├── device_versions.py      设备版本目录（target_kind = bino / six）
        │   ├── ssh_common.py           公共 Paramiko SSH/SFTP + SHA-256 工具
        │   ├── javassh.py              Python 侧的 JSch 桥
        │   └── android_entry.py        启动入口，覆写 server.connect_device
        ├── assets/web/                 前端页面（index.html / app.js / app.css / cam_player.html / demo*.json / logo）
        └── res/                        mipmap 自适应图标 + values/colors.xml
```

## ⚠️ 内置升级包不在本仓库

四份二进制资源是供应商发布物，**不入公开仓库**（`.gitignore` 已忽略），只保留版本号与说明文件便于溯源：

| 路径 | 内容 | 大小 | 保留的元数据 |
| --- | --- | --- | --- |
| `assets/upgrade_pkg/` | 双目固件 **0.4.19**（`orbbeccap-0.4.19-armhf.tar.gz.bin`、`hand_bigin2.img`、设备脚本、`ssh-release.pub`） | ~11 MB | — |
| `assets/upgrade_pkg_six/` | 六目固件 **2.6.99**（`cyber-cap-2.6.99-aarch64.tar.gz.bin`）+ 腕部固件 **1.8.92**（`cyber-wrist-1.8.92-armhf.tar.gz.bin`，含 `yolov8n.rknn`） | 36.7 + 9.4 MB | `VERSION` / `WRIST_VERSION` / `RELEASE_NOTES_*.md` |
| `assets/yolo_pkg/` | YOLO 手势模型 `hand_yolo_640x416.rknn`（yolo11n） | 13 MB | `VERSION` / `hand-model.sha256` |

要从零编译，需把这三份放回对应路径。校验值：

```
4dbbd4655708dd18423e339be1bb35a0d6a671901535fbed85910c0cdd45bb94  cyber-cap-2.6.99-aarch64.tar.gz
e8ea39d4bbdd151cd5139650ef97763ecebc438cb455db56590dcf7b34f7cfd2  hand_yolo_640x416.rknn
```

`upgrade.py` 在 `prepare_bundled` 时会做必需文件校验与 SHA-256 核对，缺文件或值不符会直接报错。

`assets/upgrade/` 是 App 运行期导出到 `getFilesDir()/upgrade/` 的镜像（按 hash 前缀命名），不是源码，已在 `.gitignore` 中忽略。

## 构建

依赖：JDK 17、Android SDK 34、Gradle 8.7（工程未带 wrapper）。

```bash
cd android
export JAVA_HOME=<jdk17>
export ANDROID_HOME=<android-sdk>
export GRADLE_USER_HOME=<gradle-home>
gradle --no-daemon assembleRelease
```

产物：`app/build/outputs/apk/release/app-release.apk`（2.5 约 166 MB）。

`abiFilters` 目前是 `arm64-v8a + x86_64`。x86_64 只用于模拟器，现场设备跑 arm64 —— **只保留 arm64 可把包压到约 56 MB**。

`noCompress "bin","rknn"`：固件与模型不压缩，设备端可直接按原始字节读取，别去掉。

本机原始构建环境：Gradle 在 `C:/tmp/apkbuild/gradle-8.7`，SDK 在 `C:/tmp/apkbuild/sdk`。换机需重搭，见仓库 `docs/版本盘点_20261204.md` §3。

> 本机若遇到 Chaquopy 的 `installReleasePythonRequirements` 失败，通常是 pip 清理旧 `dist-info` 被系统安全钩子拦下（不是网络问题）。前提依赖已装齐，可加 `-x installReleasePythonRequirements` 跳过。

## 另一条构建路径：`tools/build_apk.py`（0.4.19 就是这样出的）

不重编 Gradle，直接拿一个已签名 APK 当底座，替换 `assets/upgrade_pkg/` 与 Python / web 资源，再用原签名重签 —— 好处是**保住应用签名可覆盖安装**，代价是 versionCode/versionName 不变（0.4.19 包的 manifest 仍是 code 8 / v1.7）。

```bash
python tools/build_apk.py <原APK> <输出APK> [--polished]
```

`--polished` 时使用当前 `app/src/main/` 下的 python 与 web 资源（即本仓库源码），否则只换固件、沿用原 APK 内的应用代码。

## 第三条路径：`tools/patch_apk_web.py`（2.5 就是这样出的）

只改网页、不碰 Android 原生程序与 Python 服务时，用这个更精确。它读 v2.4 原包，二进制改 `AndroidManifest.xml` 里的 versionName / versionCode（校验 `2.4` 与 `14` 精确匹配，否则拒绝），替换 `assets/web/` 全部文件，保留 zip 对齐，输出未签名 APK。

```bash
python tools/patch_apk_web.py app-release-2.4.apk build/doctor-2.5-unsigned.apk
apksigner sign --ks <keystore> --out build/doctor-2.5.apk build/doctor-2.5-unsigned.apk
```

脚本内置底座 SHA-256 校验（`0a2afc3b…ac32f`），换底座会直接报错。重建结果与 [v2.5 发布包](../releases/tag/v2.5) 逐字节一致。

⚠️ 这条路不包含 python / java 的改动。2.5 之前 2.4 已把 python 侧改完（经 `.pyc` 与仓库源码逐字节核对一致），所以只换 web 是安全的；以后若动了 python，必须走 Gradle 全量构建。

## 第四条路径：`tools/v27/`（2.7 ~ 2.9 就是这样出的）

2.7 起不走 Gradle 全量构建，而是在 **2.5 交付包** 上做「注入 DEX 补丁 + 换 web/python 资源 + 改 manifest 版本号」的增量打包。原因是 Gradle 全量构建一步要用 Chaquopy 装 pip 依赖，离线环境下会被本机安全钩子拦掉，跑一次十几分钟还不稳定。

```powershell
# 产出 build/doctor-2.9-unsigned.apk 与 build/doctor-2.9-arm64-unsigned.apk，并签名
powershell -ExecutionPolicy Bypass -File tools/v27/repack_v27.ps1
```

链路拆开看：

| 文件 | 作用 |
| :--- | :--- |
| `DoctorV27Native.java` | 原生能力：返回键拦截、报告原子保存（`MediaStore` + `IS_PENDING`）、系统分享、导入包缓存清理、WebView 权限来源校验、PNG 抓拍落盘 |
| `DoctorV27Patch.java` | dexlib2 字节码补丁器，把上述能力注入 2.5 的 `v27.dex`（内置目标方法签名与寄存器不变量断言） |
| `build_v27.py` | 组包：换 `assets/web/` 与 `python/*.pyc`、删 `assets/upgrade/` 死目录、可选去 `x86_64` 出 arm64 精简版、改 manifest 版本号、签发 |
| `repack_v27.ps1` | 一键串起上面全部步骤，同时产出通用版与 arm64 精简版 |
| `verify_v27_e2e.py` | 实包端到端验证：APK 结构、Chaquopy SHA-1、DEX 符号、启服 + SSRF/PIN 429/路径隔离/抓拍、部署包依赖 |
| `test_doctor_v27.py` | `doctor_v27.py` 的单元测试（六目/腕表体检与报告渲染、电量预检、安全拦截） |

构建防呆：`build_v27.py` 会校验编译出的 `.pyc` magic 与原 `app.imy` 完全一致，自动更新 `assets/chaquopy/build.json` 的 SHA-1，并保持 `.so` 16KB 对齐与 zip `flag_bits` 干净。

⚠️ 这条路的代价是**仓库里的 `build.gradle` 版本号不等于交付版本号**（停在 15 / 2.5）。`assembleRelease` 只能得到 2.5 基线、不带 v27 扩展；要出 2.7+ 必须走上面的 `repack_v27.ps1`。

## 与其它形态的关系

| 形态 | 目录 | 状态 |
| --- | --- | --- |
| Android APK | `android/`（本目录） | **主交付**，2.9 |
| 桌面 Tkinter 版 | `源码/` | 停在 v1.0，无升级功能，仅历史留存 |
| 局域网 Web 版 | `手机版/设备医生-手机版/` | 与 APK 同源 `doctor_core.py`，可独立跑 |
| 早期只读单文件版 | `旧版-只读体检/` | 仅体检，无修复 |
