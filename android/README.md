# TG2QQ 贴纸面板 — 安卓端 V1（Kotlin + Jetpack Compose）

与 PC 端共用 **StickerVault** 数据协议：`manifest.json` + `packs/<pack_id>/{thumb,media}/<md5>.<ext>`。
V1 目标：**局域网扫码增量同步 + 悬浮球不抢焦点秒发**。

## 技术栈
- Kotlin 1.9.24 · Jetpack Compose (BOM 2024.06) · Material 3 深色
- minSdk 26 (Android 8.0) · targetSdk 34 · 仅 `arm64-v8a`
- OkHttp 4 / kotlinx.serialization / Coil / ZXing(mJourneyApps)

## 目录与核心类
```
app/src/main/java/com/tg2qq/stickerpanel/
  App.kt                     Application + 通知渠道
  MainActivity.kt            Compose 主界面（表情库 / 同步 / 设置 三 Tab）
  QrScanActivity.kt          ZXing 扫码，回传 PC 二维码文本
  data/
    VaultModels.kt           Manifest / Group / Pack / Item（@Serializable）
    VaultPaths.kt            StickerVault 目录规范
    VaultRepository.kt       manifest 读写 / 文件定位 / md5 索引 / 占用统计
    SyncClient.kt            OkHttp 增量同步（按 md5 差集只下缺失 thumb/media）
    SyncResult.kt            SyncStats
    QrPayload.kt             {"url","token","version"}
  ui/theme/Theme.kt          Material3 深色配色（与 PC 令牌对齐）
  ui/library/                LibraryScreen + LibraryViewModel（分组/标签搜索网格）
  ui/sync/                   SyncScreen + SyncViewModel（扫码/手动地址/进度）
  ui/settings/               SettingsScreen + SettingsViewModel（悬浮球大小/透明度/清理缓存）
  ui/components/StickerTile.kt
  floating/
    FloatingPanelService.kt  ForegroundService + 悬浮球/展开面板 + 瞬时获焦写剪贴板
    ClipboardSender.kt       FileProvider content:// + 授予 QQ/微信读权限 + ClipboardManager
    FloatingConfig.kt
  importer/StickerSourceImporter.kt   V2 三引擎接口预留（Telegram/OneBot/相册）
  util/ Md5.kt / Prefs.kt / Permissions.kt
```

## 发图闭环（不抢焦点）
收起态悬浮球 `FLAG_NOT_FOCUSABLE`（不干扰微信/QQ 打字）→ 点击展开磨砂面板 →
单击表情：`FileProvider` 造 `content://` + 瞬时移除 `NOT_FOCUSABLE` 获焦 →
`ClipboardManager` 写入（并 grant QQ/微信读 URI）→ 立即恢复 `NOT_FOCUSABLE` 并收起 + Toast「已复制」。

## 构建
```bash
# 需 JDK17 + Android SDK(platform 34 / build-tools 34.0.0)
cd android
# local.properties 写 sdk.dir=<你的 Android SDK 路径>
./gradlew :app:assembleDebug       # 或已安装的 gradle 8.7：gradle :app:assembleDebug
# 产物：app/build/outputs/apk/debug/app-debug.apk
```
> `local.properties`、`.gradle/`、`build/` 已在 `.gitignore` 中忽略。

## 与 PC 端联调
1. PC 端托盘「同步到手机…」→ 生成二维码（内含 `url`+`token`）；
2. 手机「同步」页扫码 → 自动填充地址与 Token → 「开始同步」增量拉取；
3. 「设置」授予悬浮窗权限 → 「启动悬浮球」→ 在微信/QQ 中单击表情粘贴发送。

---

## 真机修复记录（v1.1）

**问题：输入法显示【图片】但 QQ 粘贴无反应。** 根因是 FileProvider 私有 URI 未对输入法/QQ 授权，或对方拒绝读取。

修复（`floating/StickerSender`，默认开启 MediaStore 兼容模式）：
- **主通道 = MediaStore 兼容写入**：把图片写入系统相册临时条目 `Pictures/StickerVault/sticker_<时间戳>.ext`
  （`IS_PENDING=1` 写入 → 置 0 提交），用其**公开 content:// URI** 写剪贴板；发送前删除上一次的临时 URI，不污染相册。
- **MIME 严格**：gif→`image/gif`、png→`image/png`、jpg→`image/jpeg`；若底层是 webp 先转真实 PNG；绝不出现 `application/octet-stream`。
- **动态授权**：遍历 `InputMethodManager.enabledInputMethodList` 的全部已启用输入法包名（覆盖搜狗/微信输入法/百度/讯飞/Gboard）+ `com.tencent.mobileqq` + `com.tencent.mm`，统一 `grantUriPermission(..., FLAG_GRANT_READ_URI_PERMISSION)`。
- **瞬时获焦**：点击时临时去掉 `FLAG_NOT_FOCUSABLE` → 写剪贴板 → 约 80ms 后恢复并收起面板；Toast「已复制，点键盘【图片】发送」。
- **设置页开关**：「MediaStore 兼容模式（推荐）/ FileProvider 纯净模式」。
- **长按兜底**：长按表情弹菜单——分享到 QQ / 分享到微信（`ACTION_SEND` + 读权限）/ 放大预览。

**悬浮窗 UI 重构：**
- 面板**水平居中、宽 94%**、圆角 20dp、贴近底部；高度约屏高 **40%**，4 列网格 + 纵向滚动（至少完整 3 行）。
- **浅色主题默认**（面板 `#F4F5F7` / 卡片白 `#FFFFFF` + 浅灰描边）；深色模式用 `#1C1F26` + `#2B303B`，杜绝纯黑配死白。
- 删除文字标题栏；第 1 行为 40dp 紧凑工具栏（胶囊搜索框 + `✕` 收起）；第 2 行为 32dp 横向分组胶囊（全部 / 最近 / 套图分组名，选中态品牌色高亮）。

---

## v1.2 发送策略重构（真机：QQ 屏蔽输入法剪贴板图片粘贴）

QQ 会屏蔽「标准输入法剪贴板图片粘贴」，并对 MediaStore 跨进程 `grantUriPermission` 限流，故改为三模式（设置页选择，或点面板顶部模式胶囊循环切换）：

- **QQ 分享直发（默认）**：`FileProvider` URI + `Intent.ACTION_SEND`（`type` 严格 `image/gif`/`image/png`，`EXTRA_STREAM` + `clipData=ClipData.newRawUri` + `FLAG_GRANT_READ_URI_PERMISSION`），优先定向 `com.tencent.mobileqq/.activity.JumpActivity` → 降级 `setPackage` → 兜底系统选择器；发完自动收起。
- **剪贴板复制**：改用 `FileProvider` URI（输入法通常无相册权限），`ClipDescription("sticker", arrayOf(mime))` 明确 MIME；`grantUriPermission` 逐包 `try-catch`，单包 `SecurityException` 不影响整体。
- **存相册（实验）**：写入 `DCIM/StickerVault/`（MediaStore `IS_PENDING` + 真实 `DATE_ADDED`，或旧版 `MediaScannerConnection.scanFile`），便于在 QQ 相册气泡里选第一张发送。
- **错误提示**：任何分享/复制异常都 Toast 具体异常类型（如 `SecurityException` / `IOException` / `FileNotFoundException`），不静默吞。
- `file_paths.xml` 已覆盖 `filesDir/StickerVault`（成品）、`cacheDir`（webp 转换临时 PNG）、`DCIM/StickerVault`（存图）。
- 版本 v1.2（versionCode 3）。


