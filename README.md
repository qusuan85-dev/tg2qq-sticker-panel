# TG2QQ Floating Sticker Panel — Windows 一体化贴纸工具

把 **Telegram 贴纸包下载转码** 与 **不抢焦点的全局悬浮秒发表情面板** 做进同一个 `.exe`：
不注入 QQ、不依赖 `.eif`，只用标准 Win32 剪贴板（`CF_HDROP`）+ `SendInput` 把贴纸贴进任意聊天框。

**规格书 §8 的 4 个阶段已全部完成**，另加一个"登录自己账号拉取表情包"的扩展功能。

---

## 🆕 V2 增量功能（本地表情获取 + 随手收图 + 分类管理）

在完全兼容 V1 数据的前提下，新增四块能力（对应 `V2 增量开发提示词.md`）：

| 模块 | 能力 | 状态 |
| :--- | :--- | :--- |
| NTQQ 本地缓存导入 | 自动探测 `文档\Tencent Files\{QQ号}\nt_qq\nt_data\Emoji`，**按前 12 字节魔数识别**（不靠后缀名），个人收藏 / emoji-recv / 商城表情分组导入，缩略图与碎片自动过滤 | ✅ 自动化自检通过（`tools/v2_import_test.py` 57 项） |
| 任意本地文件夹导入 | 选目录或把图片/GIF 拖进「分类整理」网格，复用同一套魔数识别 + 转码 + MD5 去重 | ✅ 自检通过 |
| 全局随手收图 `Alt+S` | 剪贴板收图：**优先 `CF_HDROP` 保留动图/透明通道**，无文件时回退位图；导入配置的收件箱分组并弹非抢焦点提示 | ✅ 自检通过（`tools/capture_test.py` 12 项） |
| 本地分类 + 中文标签搜索 | 管理窗口新增「分类整理」页：新建/改名/删除/拖拽排序分组、Ctrl/Shift 多选批量移动/复制/删除、编辑中文关键词标签；悬浮面板搜索框同时匹配 **标签 / emoji / 套图名**（空格分词、AND 匹配） | ✅ 自检通过（`tools/v2_ui_test.py` 25 项） |

**V2 安全边界（零风控）**：只读 NTQQ 磁盘缓存目录 + 系统剪贴板，**绝不注入 QQ 进程、绝不解密 `nt_db` 加密数据库**。

**V2 数据兼容**：旧 `config.json` / `meta.json` 无需迁移，新字段（`capture_hotkey` / `qq_data_root` / `default_inbox_pack`；`source` / `is_editable` / `md5` / `tags`）全部带默认值，V1 的 109 张真实贴纸升级后照常加载。

> 说明：NTQQ 缓存导入依赖本机真实 QQ 安装与缓存目录，自动化测试用的是**合成夹具**（覆盖 PNG/GIF/JPG/静态 WebP/动态 WebP 五种魔数分支），未在真实 QQ 客户端上做端到端验证；`Alt+S` 收图已用模拟剪贴板验证两条分支。

---

## 🎯 V2.1 精准扫描与导入前预览（NTQQ 扫描器强化）

针对"扫描结果太多、杂图/重复图混杂、直接入库不可控"，把 QQ 缓存导入改成 **两阶段**：

| 能力 | 说明 |
| :--- | :--- |
| 子目录按需勾选 | `list_emoji_subdirs()` 列出 `Emoji/` 下各子目录及文件数；`personal_emoji` 默认勾选，`emoji-recv` / `marketface` 默认不勾选并标注原因 |
| 时间窗口筛选 | 最近 5 分钟 / 15 分钟 / 1 小时 / 24 小时 / 全部 / 自定义分钟，按 `max(mtime, ctime)` 过滤，结果按时间从新到旧 |
| 硬性杂图过滤 | 路径黑名单 `thumb/thumbnail/cover/icon/aio_thumb` + 体积 <3KB + 任一边 <48px 或双均 <64px 全部剔除 |
| 同哈希多变体合并 | 按"去尺寸后缀的基名"分组，优先保留动图、其次体积最大的原图；再做 MD5 精确去重 |
| 预览勾选确认 | 扫描只读文件头/体积/尺寸/时间（**不转码**），完成后弹预览窗：统计、全选/反选/仅动图/仅静图、按时间或体积排序、分页（每页≤120）、勾选+Shift 连选、选目标分类后只导入选中的 |

**两条自测方法（规格书 §四.3）：**

1. **时间窗口过滤**：在 QQ 里滑一遍收藏表情面板（触发重新落盘）→ 打开「QQ/本地导入」勾选 `emoji-recv` → 时间范围选「最近 5 分钟」→ 扫描，预览里应只有刚加载的那几张；再把时间改成「全部时间」重复扫描，候选会明显变多。
   命令行可跑 `python tools/scanner_test.py` 的「[3] 修改时间窗口筛选」用例（用可控 `now` 验证窗口内/外）。
2. **同哈希变体合并**：`python tools/scanner_test.py` 的「[4] 同哈希变体合并」用 `abcdef123456_0/_198/_720` 三个不同分辨率文件验证合并为 1 张且保留最大（192×192）；另有 GIF vs 更大 PNG 验证"动图优先"。

**V2.1 自动化自检**：`scanner_test.py`(21) · `preview_dialog_test.py`(19) · `two_phase_test.py`(6)，均为纯逻辑/离屏测试，不依赖真实 QQ。

---

## 🧹 V2.2 默认表情过滤 + OneBot 11 云端收藏拉取

### 第一部分：过滤 QQ 默认/系统表情（本地缓存扫描）
- **路径黑名单**（相对路径任意层级，忽略大小写）：`sysface / sys_face / system / default / official / qqface / yellowface / super_emoji / superface / lottie / magic / poke / vas / aio / tab / icon / cover / banner / res / global / thumb`
- **哈希白名单**（UI 勾选「过滤 QQ 默认/系统表情（仅保留哈希缓存）」，默认开）：丢弃纯数字 ID（`^\d{1,6}$`）与系统前缀命名（`face_/sface_/sys_/emoji_/icon_/tab_/cover_/btn_/bg_/u1f_`），仅保留主干含连续 16~64 位十六进制哈希的收藏缓存文件。**仅对 NTQQ 缓存扫描生效，本地文件夹导入不启用。**
- **雪碧图/小图兜底**：体积 <5KB 且非动图跳过；宽高同时 <80px 跳过；长宽比 >3.5 跳过。
- **预览 Tooltip**：悬停显示 相对路径 / 原始文件名 / 分辨率 / 体积，便于发现漏网默认表情时补黑名单。

### 第二部分：OneBot 11 HTTP 精准拉取云端收藏（NapCat / LLOneBot / SnowLuma）
- 配置项（`config.json`，均带默认值）：`onebot_http_url`(`http://127.0.0.1:3000`)、`onebot_access_token`、`onebot_fetch_count`(500)。
- 客户端 `src/core/onebot_importer.py`：**强制直连**（`proxy=None, trust_env=False`，绝不复用 Telegram 代理）；
  - `test_connection()` → `POST /get_login_info`（5s 超时），区分连接被拒 / 401·403 Token / 超时；
  - `fetch_custom_face_urls()` → `POST /fetch_custom_face`（15s），兼容 `data` 为字符串数组或 `{url|file|src}` 字典数组，去重保序；协议端不支持时提示明确；
  - 并发下载（上限 6，UA、跳过代理、单张 15s、失败重试 1 次）→ **魔数识别真实格式** → MD5 与库去重；静态转透明 PNG、GIF 保动画、动态 WebP 走 FFmpeg 转 GIF；单张失效不中断，汇总「成功 / 失效 / 无法识别」。
- UI：QQ 导入页内「OneBot 接口精准拉取」子标签——地址/Token/数量/目标分组 + 测试连接 + 拉取并预览（复用同一预览勾选弹窗，本地已存在项**默认不勾选并标注「已存在」**），导入后 `meta.json` 记 `"source": "onebot"` 并刷新面板。

**V2.2 自检**：`system_filter_test.py`(22) · `onebot_test.py`(16，用本地 `http.server` 模拟协议端)。

---

## 🎨 V2.3 界面视觉统一（暗色设计系统）

新增 `src/ui/theme.py` 作为**唯一视觉来源**，功能不变、纯视觉重构：

- **设计令牌**：颜色（`C`）、字号阶梯（`FS`）、圆角（`R`）、间距（`SP`）集中管理，改一处全局生效；
- **矢量图标**：用 `Segoe Fluent Icons` 取代 emoji（⚙ ☑ 等），基线对齐、高 DPI 锐利、可按状态着色；
- **全局主题**：`theme.install(app)` 在窗口创建前装好 Fusion 暗色调色板 + 全局 QSS，连 `QMessageBox` / `QInputDialog` 等系统弹窗也一并暗色化；
- **深色标题栏**：`win32.window_helper.use_dark_titlebar()`（DWM，Win10 1809+ / Win11，失败静默降级），消除暗色内容配亮白标题栏的割裂感；
- 悬浮面板 / 管理窗口 / 账号页 / 分类页 / QQ 导入页 / 预览弹窗 / 托盘全部改用统一令牌与图标。

**回归**：V2/V2.1/V2.2 全部自检仍全绿（v2_ui 29 / preview 22 / two_phase 6 / capture 12 / system_filter 22 / onebot 16 / scanner 21 / v2_import 57），stage1 19/19，`--selftest` 全部通过。

---

## 📱 V3 PC ↔ 安卓 同步（StickerVault 通用数据协议）

统一 PC/安卓双端数据格式，便于「手机扫码增量同步表情库」：

```
StickerVault/
├── manifest.json                 # 全局索引（groups / packs / items，每张图带 md5）
└── packs/<pack_id>/{thumb,media}/<md5>.<ext>
```

- **PC 端导出**（`src/core/vault.py`）：`data/vault/` 镜像导出；每个套图 = 一个分组；对缺失的 `item.md5` 按成品文件**实算并回填 `meta.json`**；能用**硬链接**就不复制（实测 109 张 0.61s、零额外空间）；自动剪枝孤儿文件。
- **局域网只读同步服务**（`src/core/sync_server.py`）：随机端口 + 一次性 `X-Sync-Token`；`GET /api/sync/manifest`、`GET /api/sync/file/{pack}/{kind}/{file}`；严格路径穿越防护；流式下发。
- **二维码弹窗**（`src/ui/sync_dialog.py`）：托盘「同步到手机…」打开，后台导出 + 启动服务 + 生成含 `{url, token, version}` 的二维码，可复制连接信息/停止服务。
- 依赖新增 `qrcode`（纯 Python）。

安卓端 V1 工程见 `android/`（Kotlin + Jetpack Compose：StickerVault 读写、局域网扫码增量同步、悬浮球+瞬时获焦写剪贴板发图）。已在 JDK17 + Android SDK(34) 下 **成功构建 debug APK**（`app/build/outputs/apk/debug/app-debug.apk`，约 17MB，`com.tg2qq.stickerpanel` v1.0 / minSdk26 / target34 / arm64-v8a）。

**V3 自检**：`vault_test.py`(14) · `sync_server_test.py`(13) · `sync_ui_test.py`(6)。

---

## ⚠️ 功能验证状态（请先看这里）

| 功能 | 状态 | 说明 |
| :--- | :--- | :--- |
| 静态贴纸 `.webp` 导入 | ✅ **已验证** | 真实贴纸包 40 张全部通过 |
| 视频贴纸 `.webm` → 透明 GIF | ✅ **已验证** | 真实贴纸包 34 张全部通过（含透明通道校验） |
| 矢量贴纸 `.tgs` → 透明 GIF | ✅ **已验证** | 真实贴纸包 29 张全部通过 |
| 剪贴板 `CF_HDROP` + 模拟发键 | ✅ **已验证** | 19 项自动自检 + 真实 QQ 投递 |
| 悬浮面板 / 托盘 / 全局热键 | ✅ **已验证** | 热键呼出、不抢焦点、悬停播放均实测 |
| 打包（干净环境 exe） | ✅ **已验证** | `frozen=True` 自检全绿，冷启动 294ms |
| **账号同步（登录自己账号列出贴纸包）** | ⚠️ **未测试** | **代码已完成并通过模块级测试，但从未用真实 Telegram 账号完成过一次完整登录** |

### 关于「账号同步」为什么没有测试

它需要两样只有账号持有人才能提供的东西，开发过程中无法代劳：

1. **api_id / api_hash** —— Telegram 的硬性要求，必须在 <https://my.telegram.org/apps>
   用本人手机号登录后创建应用获得；任何合法客户端都无法绕过。
   开发环境尝试申请时被 Telegram 以「尝试次数过多」限流（共享代理出口 IP 常见问题），
   因此未能拿到可用的凭据。
2. **登录验证码 / 两步验证密码** —— 会发到账号绑定的手机上。

**在拿到这两样东西之前，请把「账号同步」当作实验性功能**：
它可能因 Telethon 版本、账号所在区域、代理稳定性等差异而失败。
已完成的验证包括：模块 API 契约、凭据读写与脱敏、会话文件管理、
用假 Telethon 跑通的枚举/限流/两步验证分支、以及**走代理真实连上 Telegram 服务器**
（返回 `API_ID_INVALID`，证明网络链路与代理传递正确）。

**不依赖账号同步的替代方案**（推荐先用这个）：
在 Telegram 里打开任意贴纸包 → 长按 → 复制链接（形如 `https://t.me/addstickers/xxx`）
→ 粘进「导入贴纸」页，一样能完整导入并秒发。

---

## 从源码运行 / 开发

```powershell
git clone https://github.com/qusuan85-dev/tg2qq-sticker-panel.git
cd tg2qq_sticker_panel

# 1) 建虚拟环境并装依赖
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2) 拉取 ffmpeg（仓库不存二进制：105MB + GPL 政策，见 THIRD_PARTY_NOTICES.md）
.venv\Scripts\python.exe tools\fetch_ffmpeg.py

# 3) 跑
.venv\Scripts\python.exe main.py
```

> Python 3.11 / 3.12 x64 均可（开发用 3.12.14）。
> 如果 `fetch_ffmpeg.py` 下载慢，可用 `--url` 指定镜像。

---

## 许可

* 本项目**源码**：[MIT](LICENSE)
* 捆绑的 `ffmpeg.exe`：**GPL v3**（再分发有额外义务，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）
* 本项目不包含任何 Telegram 贴纸内容，贴纸版权归原作者所有

---

## 进度总览

| 阶段 | 内容 | 状态 |
| :--- | :--- | :--- |
| **阶段 1** | `src/win32/` 四个底层模块 | ✅ 自动自检 **19/19** |
| **阶段 2** | 下载器 / 三格式转码 / 本地库 / 流水线 | ✅ **真实 3 包 109 张 0 失败** |
| **阶段 3** | 悬浮面板 / 格子 / 管理窗口 / 托盘 / 热键 | ✅ 5 项验收全绿 |
| **阶段 4** | 单实例锁、自检、`build.spec`、打包验收 | ✅ **exe 已构建并验证** |
| **扩展** | 账号同步（MTProto 登录列出自己账号的套图） | ✅ 代码完成，**待你提供 api_id/api_hash 实测** |

## 快速开始

**方式 A：绿色整合包（推荐给最终用户）**

解压 `build/TG2QQ_StickerPanel.zip`（87MB）→ 双击 `TG2QQ_StickerPanel.exe`。
数据存在 exe 同级 `data/`，整目录可拷贝备份。

**方式 B：源码运行**

```powershell
cd tg2qq_sticker_panel
.venv\Scripts\python.exe main.py                # 常驻托盘，Alt+E 呼出面板
.venv\Scripts\python.exe main.py --show-panel   # 启动即弹出面板
.venv\Scripts\python.exe main.py --selftest     # 环境自检（写 data/selftest_report.txt）
```

---

## 目录结构

```text
tg2qq_sticker_panel/
├── main.py                      # 入口：单实例锁 → 高DPI → 托盘/面板/热键；--selftest
├── requirements.txt
├── portable.flag                # 便携模式标记
├── src/
│   ├── models.py                # StickerPack / StickerItem / AppConfig
│   ├── config.py                # 便携路径、config.json / recents.json 原子读写
│   ├── win32/
│   │   ├── clipboard.py         # CF_HDROP 读写 + 剪贴板文字延迟还原
│   │   ├── input_sim.py         # SendInput：Ctrl+V / Enter + 完整发送时序
│   │   ├── window_helper.py     # WS_EX_NOACTIVATE、焦点回切、UIPI 检测
│   │   ├── hotkey.py            # RegisterHotKey + 监听线程
│   │   └── single_instance.py   # 命名互斥量 + 命名事件（唤起已有实例）
│   ├── core/
│   │   ├── tg_downloader.py     # Bot API：链接解析、代理、并发下载、增量
│   │   ├── converter.py         # webp→png / webm→gif / tgs→gif + 128px 缩略图
│   │   ├── pipeline.py          # 下载+转码编排
│   │   └── account_sync.py      # MTProto 账号登录 → 枚举已安装套图（扩展功能）
│   ├── storage/library.py       # 套图索引、排序、搜索、最近使用、路径安全
│   └── ui/
│       ├── sticker_tile.py      # 单格子：静态缩略图 + 悬停播放（内存关键）
│       ├── floating_panel.py    # 无焦点悬浮面板
│       ├── manager_dialog.py    # 四页：导入 / 套图管理 / 账号同步 / 基础设置
│       ├── account_tab.py       # 账号同步页
│       ├── tray.py              # 托盘图标、右键菜单、开机自启
│       └── hotkey_bridge.py     # 热键线程 → GUI 线程安全桥
├── build/
│   ├── build.spec               # PyInstaller --onedir 配置
│   ├── dist/TG2QQ_StickerPanel/ # 打包产物
│   └── TG2QQ_StickerPanel.zip   # 分发压缩包
└── tools/
    ├── stage1_cli_test.py       # 阶段 1 验收
    ├── stage2_cli_test.py       # 阶段 2 验收
    ├── stage3_cli_test.py       # 阶段 3 验收
    ├── package_check.py         # 阶段 4 打包验收（--zip 顺带打包）
    └── make_icon.py             # 生成图标
```

---

## 扩展功能：登录自己账号拉取表情包

### 为什么之前的版本做不到

Bot API 只有 `getStickerSet`（**按短名查询**），没有任何方法能"列出这个用户装了哪些贴纸包"。
枚举用户订阅必须走 **MTProto 用户账号登录**（Telegram 客户端本身就是这么做的）。

### 现在的实现

新增 `src/core/account_sync.py`（Telethon）+ 管理窗口「账号同步」页：

1. **填 api_id / api_hash** —— 到 <https://my.telegram.org/apps> 免费创建应用即得
   （页面里已放「打开申请页面」按钮）。**这一步是 Telegram 的硬性要求**：
   没有任何客户端能在不提供 api_id/api_hash 的情况下登录，所以必须先完成；
2. **手机号 + 验证码登录**（若开了两步验证再填密码），**只需一次**，
   session 存 `data/telethon.session`，之后免登录；
3. **列出账号里所有贴纸包**（含归档），勾选后一键批量导入；
4. 实际下载仍走 Bot API —— 账号登录只负责"拿到套图清单"，
   下载复用阶段 2 已验证的流水线，因此还需要在「基础设置」里填 Bot Token。

> 安全性：`api_hash` 只在本地 `data/account.json`，session 文件同样只在本地；
> 界面与日志里 api_hash 一律脱敏；「注销账号」会删除本地 session。

### 登录踩的两个坑（已修）

**坑 1：`account_sync` 原本没有代理支持 → 国内网络必然登录失败**

实测（开发机）：

| 连接方式 | 结果 |
| :--- | :--- |
| 直连 Telegram DC | ❌ **13 秒超时**（`ConnectionError: Connection to Telegram failed`） |
| 走 `127.0.0.1:7890` socks5 | ✅ 3.8 秒连接成功 |
| 走 `127.0.0.1:7890` http | ✅ 3.0 秒连接成功 |

Telethon 的 MTProto 是直连 Telegram 服务器的，与 Bot API（走 HTTPS）**完全不同的链路**。
原实现没把代理传给 Telethon，于是即使 api_id/api_hash 完全正确也永远登录不上，
报错还只是笼统的"无法连接"。

**修复**：`account_sync._telethon_proxy()` 复用 `tg_downloader.resolve_proxy()`
（即设置页里同一份代理配置），转换成 Telethon 的 proxy 元组，支持
`socks5://` / `http://` 以及带用户名密码的代理；并补上 `python-socks[asyncio]` 依赖
（Telethon 走代理的必需库，缺它会抛语焉不详的 ValueError，现已换成中文提示）。
验证：走代理 4.9 秒到达 Telegram 并收到 `API_ID_INVALID`（说明请求确实被处理）。

**坑 2：「发送验证码」按钮被禁成灰色，点了没反应也没提示**

原实现把登录相关按钮的可用性绑定在"是否已保存 api_id/api_hash"上，
用户只填了手机号时按钮就是死的，于是以为程序坏了。

**修复**：按钮永远可点；点击时若缺凭据，弹窗直接说明"必须先填 api_id/api_hash、
为什么、去哪里申请"，并提供「打开 my.telegram.org」。
页面上还会实时显示"登录将经由哪个代理"（没配代理时给出黄色警告）。

### 你需要做的

1. 打开 <https://my.telegram.org/apps>，用手机号登录，创建应用，拿到 **api_id / api_hash**；
2. 在「账号同步」页填入并保存；
3. 填手机号（带国家码，如 `+8613800138000`）→ 发送验证码 → 填验证码 → 登录；
4. 确认「基础设置」里已填 Bot Token（导入下载要用）。

> 若登录仍报"无法连接 Telegram 服务器"，先检查「基础设置」的代理是否与本机能用的
> 那一个一致（可用「测试连接」验证 Bot API 连通性，登录与下载用的是同一份代理设置）。

---

## 阶段 4：打包验收结果

```powershell
.venv\Scripts\pyinstaller.exe build\build.spec --noconfirm --clean
.venv\Scripts\python.exe tools\package_check.py --zip
```

实测（`build/dist/TG2QQ_StickerPanel/`，221.8MB；zip 87.1MB）：

| 检查项 | 结果 |
| :--- | :--- |
| exe 存在、体积合理 | ✅ 6.2MB |
| ffmpeg 随包 | ✅ `_internal/resources/bin/ffmpeg.exe`（105.5MB） |
| 应用图标随包 | ✅ `_internal/resources/icons/app.ico` |
| **rlottie.dll 随包** | ✅ `_internal/rlottie_python/rlottie.dll`（否则 .tgs 必崩） |
| `--windowed` 无控制台 | ✅ PE Subsystem = 2（GUI） |
| 冷启动 | ✅ **294ms**（目标 <3s） |
| 单实例 | ✅ 第二个实例 314ms 退出并唤起第一个，进程始终只有 1 个 |
| **冻结环境自检** | ✅ `frozen=True` 下 ffmpeg（libvpx-vp9）、**rlottie 实渲染 .tgs**、CF_HDROP、PySide6 全通过 |
| 便携模式 | ✅ 数据在 exe 同级 `data/` |

打包要点（写在 `build/build.spec` 里）：
* `--onedir` 而非 `--onefile`（启动快、杀软误报低，规格书强制）；
* PyInstaller 6.x 已移除 `collect_binaries`，改用 `collect_all('rlottie_python')`，
  并保证 DLL 落在 `_internal/rlottie_python/`（它用 `dirname(__file__)` 相对加载）；
* `upx=False`（压缩会显著提高误报率）；
* 排除 QtWebEngine/Qt3D/Multimedia 等未使用组件，缩小体积。

---

## 阶段 1~3 验收命令

```powershell
# 阶段 1：底层链路（19 项自动自检 + 真实 QQ 投递）
.venv\Scripts\python.exe tools\stage1_cli_test.py selftest
.venv\Scripts\python.exe tools\stage1_cli_test.py deliver --mode hotkey

# 阶段 2：三格式转码与下载
.venv\Scripts\python.exe tools\stage2_cli_test.py demo
.venv\Scripts\python.exe tools\stage2_cli_test.py import https://t.me/addstickers/xxx
.venv\Scripts\python.exe tools\stage2_cli_test.py verify xxx

# 阶段 3：界面
.venv\Scripts\python.exe tools\stage3_cli_test.py doctor
.venv\Scripts\python.exe tools\stage3_cli_test.py hotkey    # 真实注入 Alt+E
.venv\Scripts\python.exe tools\stage3_cli_test.py hover     # 悬停与内存
.venv\Scripts\python.exe tools\stage3_cli_test.py manager   # 四页截图
.venv\Scripts\python.exe tools\stage3_cli_test.py send --pack AnimatedHeartOK --index 1
```

---

## 实现过程中修掉的真实缺陷

| # | 缺陷 | 影响 | 修复 |
| :--- | :--- | :--- | :--- |
| 1 | 无可见窗口时 `QAbstractNativeEventFilter` 收不到 `WM_HOTKEY` | 常驻托盘时**热键完全失效且无报错** | 改用独立线程 + 阻塞 `GetMessageW`，`QMetaObject.invokeMethod` 回主线程 |
| 2 | 面板弹出后自我隐藏 | `remember_target_window()` 返回 0 时命中"已切走"判定 | 记录弹出瞬间前台作基准 + 排除本进程窗口 |
| 3 | 关管理窗口时后台线程 `RuntimeError: Signal source has been deleted` | 退出时刷异常、截断清理 | worker 统一 `emit_safe()` |
| 4 | 无时长头的 webm 产出 1540 帧 / 110 秒 GIF | 面板内存爆炸 | `-t` 硬截断 10 秒 + 帧数上限 |
| 5 | tgs 整数步长抽帧导致动画变速 33% | 播放速度不对 | 改为按时间轴重采样 |
| 6 | "成品无透明像素"被误判为失败 | 31/34 张正确转码被判错 | 用源文件判定 alpha；真正丢失才抛 `alpha_lost` |
| 7 | Windows 上 meta.json 并发读写 `PermissionError` | 偶发读失败 | 模块级读写锁 |

---

## 与规格书的偏差（请确认是否接受）

| 项 | 规格书 | 实际 | 原因 |
| :--- | :--- | :--- | :--- |
| Python | 3.11 x64 | 3.12.14 x64 | 本机只有 3.12；依赖均为 abi3 轮子 |
| PySide6 | `PySide6` | `PySide6-Essentials` 6.12.0 | 同一 Widgets 子集，省约 100MB |
| 热键实现 | `QAbstractNativeEventFilter` | **独立线程 + 阻塞 GetMessageW** | 无可见窗口时原生过滤器收不到 `WM_HOTKEY`（实测矩阵见 `hotkey_bridge.py`） |
| 面板宽度 | 约 420px | **440px** | 5×72px 格子 + 间距 + 滚动条需 384px，420 时最右列被裁 |
| 修饰键处理 | "检测或显式释放" | 显式释放（无条件） | 跨进程时 `GetAsyncKeyState` 不可信 |
| tgs 抽帧 | "按目标 fps 抽帧" | 按时间轴重采样 | 整数步长会让动画变速 |
| GIF 时长 | 未规定 | 10 秒上限 | 真实包里的坏 webm 会产出 110 秒 GIF |
| `meta.json` items | 7 字段 | 多一个 `note` | 备注搜索用；纯增量字段 |
| ffmpeg | 精简静态版 | gyan.dev essentials 9.1（GPLv3，105MB） | 已验证含 `libvpx-vp9`；分发需遵守 GPL |
| 额外依赖 | 未提及 | `telethon`（账号同步） | 规格书外的新功能所必需 |
| 额外目录 | — | `tools/`、`build/dist/`、`data/packs/` | 验收与分发所需 |

---

## 环境注意事项

1. **完整性级别决定能否注入按键**：`SendInput` 无法向完整性级别更高的窗口注入。
   QQ 与本程序同为 Medium 时正常；若单独以管理员运行 QQ 则会失效（设置页会提示）。
2. **系统代理有噪声键**：`getproxies()` 本机返回 `node_use_env` 等非代理键，必须过滤。
3. **Bot Token 与 api_id/api_hash 是两套东西**：Token（@BotFather）用于下载；
   api_id/api_hash（my.telegram.org）只用于"列账号里的套图"。
4. `.venv\Scripts\python.exe` 已装齐全部依赖（含 telethon 1.46）。

---

## 已知未完成

* **账号同步的真机验证**：需要你的 api_id/api_hash + 手机验证码（见上文）。
* **纯净 Windows 机器上的最终验收**：本机已通过 `frozen=True` 自检，
  但"未安装 Python 的全新机器"这一条需要你在目标机上解压 zip 实测。
