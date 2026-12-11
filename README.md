# OrbbecCap 设备医生 (Device Doctor)

面向 OrbbecCap 设备的现场体检工具：连接设备后自动体检，把「不放音 / 不录制 / 同步异常 / 升级后状态不对」等问题按 **阻断 / 警告 / 提示** 分级列出，每条带证据、可能原因、处理步骤和可执行的修复动作，并可导出可视化 HTML 报告。

**主交付是 Android APK（2.9）**，另有桌面 Tkinter 版与局域网 Web 版作为辅助形态。

## 功能

- **自动体检**：SSH 连设备，采集 30+ 项运行时指标，算健康分与六类评分（放音 / 录制 / 同步 / 系统 / 存储 / 网络）
- **问题分级**：阻断（该功能必然不可用）/ 警告（可能失效）/ 提示（不影响使用）
- **同步（PPS）诊断**：读头戴 `clock/*.ndjson` 轨迹，经头戴 SSH 跳板只读读取左右腕状态，判定「腕部未就绪 / 头戴未锁定」
- **身份核验**：扫本网段逐台读编号/序列号/UUID/版本，标记 `OC000`、全零 UUID、身份文件缺失
- **一键修复**：解除静音、恢复内置播放、挂载 SD、重启 ego_capd、停 observiced、ntp 校时、清 7 天前日志、重启设备（写操作全部二次确认）
- **一键升级**：内置三套厂商固件——双目 **0.4.19**、六目 **cyber-cap 2.6.99**、腕部 **cyber-wrist 1.8.92**（含 `hand_yolo_640x416.rknn` 与 `yolov8n.rknn` 模型）。自动发现同网段设备 → 预检 → 二次确认 → 部署，全过程日志可查；断线后按序列号重连核对实际版本，区分「版本已更新 / 结果待复核」；升级前对固件与模型做 SHA-256 全量核验
- **相机预览**：连上设备可直接看镜头画面，支持左右目同屏、全屏、暂停与断流重试；腕部单独一套单镜头播放器（完整/铺满、辅助网格、抓拍 PNG）
- **六目 / 腕表专项**（2.7+）：CyberCap2（RK3576）与 CyberWrist 完整体检——4 项核心 systemd 服务、3 路 udev 固定相机节点、`hand_yolo.rknn` / `yolov8n.rknn` 存在性与 SHA-256、`/data` 挂载、残留占锁；全家族补 SoC 温度 / 电池 / Wi-Fi RSSI / NPU 频率
- **离线授时**（2.7+）：无公网 AP 直连场景下把手机 UTC 时间写入设备并同步 RTC，NTP 失败自动回退
- **设备自检**（2.7+）：一键调起设备端 `postdeploy_check.sh`（只读或 5 秒真录），弹窗展示完整输出
- **审计记录**（2.7+）：升级、自检、修复结果写入 `audit.log`，App 内可查
- **浏览器上传**（2.7+）：iPhone / 电脑经局域网访问时可直接上传自定义升级包与模型，校验通过后清理旧缓存
- **本地选包**：可直接从手机里选 zip / pkg 升级，不必先传到设备
- **报告导出**：`体检报告.html` + `诊断.json` + `raw/`，可直接发研发 / 售后；支持系统分享面板与 CSV 复制
- **自动发现**：先试热点网关（192.168.50.1 / 192.168.60.1），再扫本机网段 22 端口（仅 TCP 探测）

## 目录结构

```
├── android/                  ★ 主交付：Android APK 工程
│   ├── app/src/main/python/  doctor_core / server / upgrade / device_versions / ssh_common / javassh
│   │                          + doctor_v27.py（2.7~2.9 全部扩展） / android_entry.py
│   ├── app/src/main/java/    MainActivity / SshBridge / AssetExport / NetInfo / AppPaths
│   └── app/src/main/assets/web/  前端页面（index.html / app.js / app.css / cam_player.html / wrist_player.html）
├── tools/
│   ├── build_apk.py          0.4.19 时代的换资源重签脚本
│   └── v27/                  2.7~2.9 的增量打包链：build_v27.py / repack_v27.ps1
│                             + DoctorV27Native.java / DoctorV27Patch.java（dexlib2 补丁）
│                             + verify_v27_e2e.py / test_doctor_v27.py
├── 源码/                     桌面 Tkinter 版（v1.0，仅历史留存，无升级功能）
├── 手机版/设备医生-手机版/      局域网 Web 服务版（server.py + web/，与 APK 同源核心）
├── 旧版-只读体检/              最早的单文件只读版（仅体检，无修复）
├── 报告/示例报告.html          导出的报告样例
├── docs/                     版本盘点 + 各版本更新说明（v2.5 / v2.7 / v2.8 / v2.9 / 0.4.19）
├── 使用说明.txt
└── 修复手册.txt
```

## 版本

| 版本 | 形式 | 说明 | 源码 |
| --- | --- | --- | --- |
| **2.9** | APK (code 19, 116 MB / arm64 98 MB) | 最新：腕部**单镜头预览**（wrist_player）+ 热点直连网关锁定 | ✅ `android/` |
| 2.8 | APK (code 18) | v2.7 的版本号对齐重打，无功能改动 | ✅ 同上 |
| 2.7 | APK (code 17, 116 MB / arm64 98 MB) | 六目/腕表完整体检、硬件遥测、离线授时、设备自检、审计记录、浏览器上传；包瘦身 47.5 MB（清 `assets/upgrade/` 死目录） | ✅ 同上 + `tools/v27/` |
| 2.5 | APK (code 15, 166 MB) | **双目同屏** + 稳连策略；沿袭相机预览、腕部固件 1.8.92 | ✅ `android/`（提交 `101b5ea`） |
| 2.4 | APK (code 14, 165 MB) | 相机预览浮层 + 腕部固件 **1.8.92** 下发 + 升级进度状态机 + 自适应图标；2.5 的打包底座 | ✅ 同上 |
| 2.4-preview | APK (code 14) | 双目同屏中间构建，versionCode 未变，仅供追溯 | — |
| 2.0 | APK (code 10, 106 MB) | 六目固件 **2.6.99** + YOLO 手势模型下发、SHA-256 核验、手机本地选包、App 更名 CyberOrigin | ✅ 同上 |
| 1.8 | APK (code 9) | 修正版本号显示（0.4.19 的包曾停留在 1.7），Gradle 全量重编 | ✅ 同上 |
| 0.4.19 | APK (code 8, 显示 v1.7) | 内置固件 0.4.7→**0.4.19**，深色+薄荷绿 UI，升级结果自动重连核对 | ✅ `android/` + `tools/build_apk.py` |
| v1.7 | APK (code 8) | 内置固件 0.4.7：同步诊断 + 自动发现升级 + 结果恢复 | ✅ `android/`（已被覆盖） |
| v1.6 | APK (code 7) | 升级流程与版本目录完善 | — |
| v1.5 | APK (code 6) | 升级页改自动发现、首页一键升级入口 | — |
| v1.4 | APK (code 5) | 结果页升级卡片、重开恢复上次结果 | — |
| v1.0 | exe / zip | 桌面 Tkinter 版，体检 + 一键修复 + 报告 | ✅ `源码/` |
| 只读版 | exe / zip | 最早单文件版，仅体检 | ✅ `旧版-只读体检/` |

v1.4 / v1.5 / v1.6 的构建产物见 [Releases](../../releases)；v1.1–v1.3 无归档产物。完整盘点见 [docs/版本盘点_20261204.md](docs/版本盘点_20261204.md)，0.4.19 变更见 [docs/更新说明-0.4.19.md](docs/更新说明-0.4.19.md)。 2.5 变更见 [docs/更新说明-v2.5.md](docs/更新说明-v2.5.md)。

## 运行环境

| 项 | 要求 |
| --- | --- |
| 客户端（APK） | Android 10+（minSdk 29），约 53 MB，内置 Python 运行时 |
| 客户端（桌面版） | Windows 10 / 11 64 位，exe 已内置运行时，无需装 Python |
| 设备 | 需 root 密码，默认 `cyber2077`（可用环境变量 `ORBBECCAP_DEVICE_PASSWORD` 覆盖） |
| 网络 | 手机/电脑与设备互通（设备热点密码 `cyber6688`，头戴网关 `192.168.50.1`，腕部网关 `192.168.60.1`） |

## 编译 APK

见 [android/README.md](android/README.md)。注意：内置升级包 `assets/upgrade_pkg/`（供应商 0.4.7 固件，14 MB）**不在本仓库**，需自行放入后才能完整构建。

## 从源码跑桌面版 / Web 版

```bash
cd 源码 && python 设备医生.py

cd 手机版/设备医生-手机版 && sh 安装.sh && sh 启动.sh
```

详见 [使用说明.txt](使用说明.txt) 与 [修复手册.txt](修复手册.txt)。
