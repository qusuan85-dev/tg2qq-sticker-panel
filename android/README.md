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
