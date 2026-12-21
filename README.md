# 🦊 TG2QQ 贴纸面板

**一站式贴纸工具（Windows + Android）**：Telegram 贴纸下载转码 · QQ 本地表情导入 · 不抢焦点悬浮秒发 · PC↔手机同步。

> 不注入 QQ、不解密任何数据库，只用标准 Win32 剪贴板（`CF_HDROP`）+ `SendInput`，把贴纸「贴」进任意聊天框。
> 纯本地运行，只读磁盘缓存与剪贴板。

<p>
  <a href="https://github.com/qusuan85-dev/tg2qq-sticker-panel/releases/latest"><img alt="release" src="https://img.shields.io/github/v/release/qusuan85-dev/tg2qq-sticker-panel?color=2EC4B6"></a>
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%2010%2F11%20%C2%B7%20Android%208%2B-2EC4B6">
  <img alt="python" src="https://img.shields.io/badge/python-3.11%20%7C%203.12-blue">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
</p>

## Windows v3.3.2 · Aurora

修复点击齿轮后设置窗口仍处于隐藏或最小化状态的问题。点击齿轮将收起悬浮面板并打开「基础设置」。也可用 `TG2QQ_StickerPanel.exe --settings` 启动程序并打开设置。

- 点击「全部分类」搜索套图，点击「★ 收藏」查看跨分类收藏。收藏引用原图，删除原图后收藏也会失效。
- 悬停约半秒查看大图。点击「⋯」或按 Ctrl + 右键管理单张表情，普通右键仍按原配置操作。只读套图可复制到本地分类。
- 把图片文件拖入面板，自动收进默认收件箱。大分类采用虚拟滚动，仅保留可见区域附近的贴纸控件。

**升级方式**　v3.2.0 及以上版本用户右键托盘图标选择「检查更新」。更早版本请退出程序，备份数据，解压新版后将原有的 `data` 文件夹放在新版主程序旁边。更新前请等待导入和同步完成。

发送前请先点选聊天输入框。程序会检查目标窗口，但无法识别同一窗口内切换聊天对象。需要手动确认时请选择「仅粘贴」。

[下载 Windows 便携版](https://github.com/qusuan85-dev/tg2qq-sticker-panel/releases/tag/v3.3.2)

按 **Alt + E** 呼出新版面板。顶部可搜索全部表情、切换直接发送和仅粘贴。底部头像栏支持滚轮和左右箭头，悬停可查看套图名称。升级时请先退出旧版，保留自己的 `data` 目录。

---

## ✨ 亮点

- **四路表情来源**：Telegram 贴纸包 · NTQQ 本地缓存 · OneBot 11 云端收藏 · 全局剪贴板随手收图。
- **零二次转码**：`webp→透明 PNG`、`webm→透明 GIF`（`libvpx-vp9` 保 Alpha）、`tgs→透明 GIF`（rlottie），一次转好直接发。
- **不抢焦点秒发**：悬浮面板常驻托盘，`Alt+E` 呼出，左键秒发、右键仅入框，全程不打断打字。
- **精准导入**：扫描 NTQQ 缓存先「预览勾选」再入库，路径黑名单 + 哈希白名单 + 时间窗口 + 同图多变体合并，杂图/系统表情一网打尽。
- **PC ↔ 手机同步**：统一 `StickerVault` 数据协议，扫码即可把表情库增量同步到安卓 App。
- **暗色设计系统**：统一设计令牌 + 矢量图标 + 全局 QSS + 深色标题栏，全窗口一致。

---

## 🚀 快速开始

### 方式 A · 下载发行版（推荐）

前往 **[Releases](https://github.com/qusuan85-dev/tg2qq-sticker-panel/releases/latest)**：

| 文件 | 说明 |
| :--- | :--- |
| `TG2QQ-Aurora-v3.3.2-Windows-x64.zip` | **Windows 端**，解压即用（便携模式，含 ffmpeg）。双击 `TG2QQ_StickerPanel.exe`。 |
| `TG2QQ_StickerPanel-android-v1.0.apk` | **安卓端** V1（arm64-v8a，minSdk 26），可直接侧载安装。 |

> Windows 数据存在 exe 同级 `data/`，整个目录拷走即可备份。

### 方式 B · 从源码运行（Windows）

```powershell
git clone https://github.com/qusuan85-dev/tg2qq-sticker-panel.git
cd tg2qq_sticker_panel

python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 仓库不存 ffmpeg 二进制（105MB + GPL），一键拉取：
.venv\Scripts\python.exe tools\fetch_ffmpeg.py

.venv\Scripts\python.exe main.py
```

Python 3.11 / 3.12 x64 均可。`main.py --selftest` 可跑环境自检。

---

## 🎛 核心用法（Windows）

| 操作 | 说明 |
| :--- | :--- |
| `Alt + E` | 呼出 / 收起悬浮表情面板（可在设置改） |
| 面板内 **左键** | 直接发送当前表情 |
| 面板内 **右键** | 仅上屏（进入输入框，不自动发送） |
| `Alt + S` | **随手收图**：复制图片/GIF 后按此键，一键收录到收件箱分组 |
| 托盘 → 导入与设置 | 导入 / 分类整理 / 账号同步 / 基础设置 |
| 托盘 → **同步到手机** | 生成二维码，手机扫码增量同步 |

**表情来源与导入**（「导入与设置」窗口）：

1. **Telegram**：粘贴 `https://t.me/addstickers/xxx` 链接即下载转码；或用「账号同步」登录个人账号列出全部贴纸包。
2. **NTQQ 本地缓存**：自动探测 `文档\Tencent Files\{QQ号}\nt_qq\nt_data\Emoji`，按前 12 字节**魔数识别**真实格式（不靠后缀名）。
3. **OneBot 11 云端收藏**：对接 NapCat / LLOneBot，`/fetch_custom_face` 精准拉取账号云端收藏。
4. **本地文件夹 / 剪贴板**：选目录或拖入图片；`Alt+S` 收图优先保留 GIF 动图与透明通道。

---

## 🔍 精准导入（两阶段）

针对 NTQQ 缓存「扫描结果太多、杂图重复混杂」，导入流程分两步：

1. **轻量扫描**（只读文件头/体积/尺寸/时间，**不转码**）→
2. **预览勾选**（统计、全选/反选/仅动图/仅静图、按时间或体积排序、分页、Shift 连选）→ 只转码选中的。

过滤规则：
- 子目录按需勾选（`personal_emoji` 默认勾选，`emoji-recv` / `marketface` 默认不勾选）
- 时间窗口：最近 5 / 15 分钟、1 / 24 小时、全部、自定义
- 路径黑名单（`sysface/system/default/aio/icon/cover/banner/…`）+ **哈希白名单**（仅保留 16~64 位十六进制缓存名）
- 雪碧图兜底：非动图 <5KB、宽高同时 <80px、长宽比 >3.5 跳过
- **同哈希多变体合并**：优先动图、其次最大体积原图；再按 MD5 全局去重

---

## 🔗 StickerVault：PC ↔ 安卓通用数据协议

双端读写同一套目录，保证零二次转码与极简增量同步：

```
StickerVault/
├── manifest.json                     # 全局索引（groups / packs / items，每张含 md5）
└── packs/<pack_id>/
    ├── thumb/<md5>.png               # 128px 静态缩略图（列表秒开）
    └── media/<md5>.gif               # 成品原图（透明 GIF/PNG，直接发送）
```

- **PC 端导出**：`data/vault` 镜像导出，每个套图 = 一个分组，缺失 `md5` 按成品实算并回填；硬链接零拷贝。
- **局域网只读服务**：随机端口 + 一次性 `X-Sync-Token`，`GET /api/sync/manifest` 与 `/api/sync/file/{pack}/{kind}/{file}`，路径穿越防护。
- **安卓增量同步**：扫码拿到 `{url, token}`，按 md5 差集**只下载本地缺失的文件**，完成后原子替换 manifest。

---

## 📱 安卓端 V1

`android/` 目录（Kotlin 1.9 + Jetpack Compose + Material 3 深色）：

- **StickerVault 读写层** + OkHttp 局域网扫码增量同步；
- **悬浮球 ForegroundService**：贴边半透明球（`FLAG_NOT_FOCUSABLE`，不干扰打字）→ 点击展开磨砂面板；
- **绕过 Android 10+ 剪贴板限制**：单击表情时经 `FileProvider` 生成 `content://`，**瞬时移除 `NOT_FOCUSABLE` 获焦**写剪贴板（并授予 QQ/微信读权限）→ 恢复并收起 + Toast；
- 已在本机 **JDK17 + Android SDK 34 + Gradle 8.7** 成功 `assembleDebug`（`app-debug.apk`，arm64-v8a）。
- 详见 [android/README.md](android/README.md)。

---

## 🧱 技术亮点

| 难点 | 方案 |
| :--- | :--- |
| **透明 GIF 保真** | ffmpeg `-c:v libvpx-vp9` 必须在 `-i` 之前（输入解码器），否则 Alpha 丢失变黑；已用负面对照验证 |
| **无可见窗口时全局热键** | Qt `QAbstractNativeEventFilter` 收不到 `WM_HOTKEY` → 改用独立线程 + 阻塞 `GetMessageW`，`QMetaObject.invokeMethod` 回主线程 |
| **不抢焦点** | `WS_EX_NOACTIVATE` + `FLAG_NOT_FOCUSABLE` + 前景基准窗判定，弹出后面板不自我隐藏 |
| **粘贴即发** | `CF_HDROP` 写剪贴板 → `Ctrl+V` → 按配置延迟 `Enter`；无条件清理残留修饰键防「粘贴纯文本」 |
| **tgs 时长不变速** | 按时间轴重采样而非整数步长跳帧 |

---

## 📁 目录结构（Windows 端核心）

```
main.py                    入口：单实例锁 → 高DPI → 托盘/面板/热键；--selftest
src/
  win32/    clipboard.py · input_sim.py(CF_HDROP/SendInput) · window_helper.py · hotkey.py · single_instance.py
  core/     tg_downloader.py · converter.py(三格式转码) · pipeline.py · qq_importer.py(NTQQ扫描)
            onebot_importer.py · account_sync.py · vault.py(StickerVault) · sync_server.py
  storage/  library.py(套图索引/搜索/分类/去重)
  ui/       theme.py(设计系统) · floating_panel.py · sticker_tile.py · manager_dialog.py
            qq_import_tab.py · category_tab.py · import_preview_dialog.py · sync_dialog.py · tray.py …
android/    Kotlin + Jetpack Compose 安卓端 V1 工程
tools/      各阶段 CLI 自检与打包脚本
build/      build.spec(PyInstaller) …
```

---

## 🛠 构建

**Windows 端**（PyInstaller `--onedir`，非 onefile）：

```powershell
.venv\Scripts\pyinstaller.exe build\build.spec --noconfirm --clean
# 产物：build/dist/TG2QQ_StickerPanel/
```

**安卓端**（需 JDK17 + Android SDK 34）：

```bash
cd android
# local.properties 写 sdk.dir=<你的 Android SDK 路径>
gradle :app:assembleDebug        # 或 Android Studio 直接 Run
# 产物：app/build/outputs/apk/debug/app-debug.apk
```

---

## ✅ 测试

自动化自检（纯逻辑 / 离屏，不依赖真实 QQ 或手机）：

| 类别 | 用例 |
| :--- | :--- |
| 底层链路 | `stage1_cli_test` **19/19**（剪贴板 / SendInput / 热键 / 无焦点） |
| 转码与库 | `v2_import_test` **57**、`scanner_test` **21**、`system_filter_test` **22** |
| 预览与流程 | `preview_dialog_test` **22**、`two_phase_test` **6**、`v2_ui_test` **29** |
| 收图 / OneBot | `capture_test` **12**、`onebot_test` **16**（本地模拟协议端） |
| 同步（V3） | `vault_test` **14**、`sync_server_test` **13**、`sync_ui_test` **6** |

```powershell
.venv\Scripts\python.exe tools\stage1_cli_test.py
.venv\Scripts\python.exe main.py --selftest   # 环境自检
```

---

## ⚠️ 验证状态与已知限制（如实说明）

| 功能 | 状态 |
| :--- | :--- |
| Telegram 三格式下载转码（真实 109 张） | ✅ 已验证 |
| 悬浮面板 / 托盘 / 全局热键 / 不抢焦点 / 秒发 | ✅ 已验证 |
| 打包 exe（`frozen=True` 自检、冷启动 ~294ms） | ✅ 已验证 |
| NTQQ 本地导入 / 过滤 / 预览 | ✅ 合成夹具全覆盖；⚠️ 未在真实 QQ 客户端端到端 |
| OneBot 11 拉取 | ✅ 本地模拟协议端；⚠️ 未接真实 NapCat/LLOneBot |
| PC↔安卓 同步服务 | ✅ 本机 HTTP 联调；⚠️ 未跨真实设备网络 |
| 安卓 APK | ✅ 编译通过；⚠️ **悬浮窗/瞬时获焦写剪贴板须真机验收**（各 ROM 权限差异大） |
| 账号同步（登录自己 Telegram 账号枚举贴纸包） | ⚠️ **未用真实账号完成登录**（需自备 api_id/api_hash + 验证码） |

**不依赖账号同步的替代**：Telegram 打开贴纸包 → 长按复制链接（`t.me/addstickers/xxx`）→ 粘进「导入贴纸」页即可。

---

## ❓ 常见问题

- **热键没反应？** 组合键可能被占用，设置页换一个；程序需常驻托盘。
- **发送失败？** QQ 以管理员运行时完整性级别更高，`SendInput` 无法注入 → 让 QQ 与本程序同权限。
- **tgs 贴纸解析失败？** 打包版已内置 `rlottie.dll`；源码运行需 `pip install rlottie-python`。
- **手机扫码连不上？** 确认在同一局域网，并在 Windows 防火墙放行本程序（专用网络）。
- **Bot Token 与 api_id/api_hash 是两套**：Token（@BotFather）用于下载；api_id/api_hash（my.telegram.org）仅用于登录枚举。

---

## 📜 许可

- 本项目**源码**：[MIT](LICENSE)
- 捆绑的 `ffmpeg.exe`：**GPL v3**（再分发有额外义务，见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）
- 本项目不含任何 Telegram/QQ 贴纸内容，贴纸版权归原作者所有。

---

<p align="center">
  <a href="https://github.com/qusuan85-dev/tg2qq-sticker-panel/releases/latest">下载最新版</a> ·
  <a href="android/README.md">安卓端说明</a> ·
  <a href="THIRD_PARTY_NOTICES.md">第三方组件</a>
</p>
